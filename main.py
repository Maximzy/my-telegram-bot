import sqlite3, uuid, logging, threading, os, re, json, math, sys, urllib.request, urllib.parse, random, asyncio, time, collections, secrets, hmac as _hmac_mod, hashlib as _hashlib_mod, copy, base64, ipaddress
from email.parser import BytesParser
from email.policy import default as _email_policy
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, KeyboardButton, LabeledPrice
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters, PreCheckoutQueryHandler

# ── Database compatibility layer (SQLite + PostgreSQL) ──
from db_compat import (
    get_connection,
    get_table_columns,
    table_exists,
    USE_POSTGRES,
    _adapt_sql,
    borrow_pg_connection,
    return_pg_connection,
    is_pg_disconnect_error,
    sql_amount_int,
    upgrade_telegram_id_columns_to_bigint,
    revive_pg_wrapper,
)
import growth_features
import shop_plus
import crypto_rates
import fragment_prices
import fragment_delivery
import owner_alerts
import customer_features
import crypto_verifier
import gift_certificates
import i18n
from auth_security import (
    INIT_DATA_HEADER,
    ADMIN_TOKEN_HEADER,
    admin_password_configured,
    admin_password_matches,
    claimed_user_id,
    user_id_matches_init_data,
    validate_telegram_init_data,
)

# ── Payment service: Monobank verification + FazerCards auto-delivery ──
import payment_service
from payment_service import (
    verify_and_deliver as _ps_verify_and_deliver,
    monobank as _monobank_client,
    fazercards as _fazercards_client,
    verify_fazercards_webhook as _verify_fc_webhook,
    notify_telegram as _ps_notify_telegram,
    get_offer_id_for_pack as _get_offer_id,
    is_auto_deliverable as _is_auto_deliverable,
    extract_uc_amount as _extract_uc,
)

# --- НАЛАШТУВАННЯ ---
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
if TOKEN.upper().startswith("TELEGRAM_BOT_TOKEN"):
    TOKEN = TOKEN[len("TELEGRAM_BOT_TOKEN"):].strip()
if not TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is not set!")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
if not admin_password_configured(ADMIN_PASSWORD):
    logging.warning("⚠️  ADMIN_PASSWORD не задан в env — вхід в адмін-панель за паролем вимкнено. Встановіть секрет ADMIN_PASSWORD!")
PAYMENT_CARD = os.environ.get("PAYMENT_CARD", "4874070020367247")
MY_ID = int(os.environ.get("OWNER_ID", "1440236609"))
SHOP_TAG = os.environ.get("SHOP_TAG", "@NezukoUCShop")
STARS_RATE_DEFAULT = float(os.environ.get("STARS_RATE", "0.81"))
STARS_RATE = STARS_RATE_DEFAULT
PREMIUM_PACKS_BASE = [
    {"id": "prem_3m",  "label": "Telegram Premium 3 міс",  "price": 530},
    {"id": "prem_6m",  "label": "Telegram Premium 6 міс",  "price": 700},
    {"id": "prem_12m", "label": "Telegram Premium 12 міс", "price": 1250},
]

SETTINGS_CACHE_TTL_SEC = 60
PRICES_CACHE_TTL_SEC = 45
SSE_SNAPSHOT_TTL_SEC = 18
GLOBAL_READ_CACHE_TTL_SEC = 45
USER_READ_CACHE_TTL_SEC = 20
WHEEL_NOTIFY_DELAY_SEC = 6.5

_settings_lock = threading.Lock()
_settings_cache = {}
_settings_cache_loaded_at = 0.0
_settings_cache_ready = False
_read_cache_lock = threading.Lock()
_global_read_cache = {}
_user_read_cache = {}

_PRICE_SETTING_KEYS = {
    "active_sale",
    "auto_pricing_enabled",
    "auto_pricing_round_step",
    "auto_pricing_default_markup_pct",
    "usd_uah_manual",
    "usd_uah_use_manual",
    "stars_rate",
    "tg_stars_rate",
    "tg_stars_min",
    "tg_stars_max",
    "paid_wheel_price",
    "fragment_auto_price_enabled",
    "fragment_markup_pct",
    "prem_3m_price",
    "prem_6m_price",
    "prem_12m_price",
}
STARS_MIN_DEFAULT = 50
STARS_MAX_DEFAULT = 100000
PAID_WHEEL_PRICE_DEFAULT = 40
_PACK_PRICE_SUFFIX_RE = re.compile(r"\s*-\s*\d+\s*грн(?:\s*\([^)]*\))?\s*$", re.IGNORECASE)
_STARS_PACK_RE = re.compile(r"⭐\s*(\d+)\s*Зірок", re.IGNORECASE)


def _load_settings_cache_locked(force=False):
    global _settings_cache, _settings_cache_loaded_at, _settings_cache_ready
    now = time.time()
    if (
        not force
        and _settings_cache_ready
        and (now - _settings_cache_loaded_at) < SETTINGS_CACHE_TTL_SEC
    ):
        return
    rows = db_query("SELECT key, value FROM settings")
    loaded = {}
    for row in rows or []:
        if row and row[0] is not None:
            loaded[str(row[0])] = "" if row[1] is None else str(row[1])
    _settings_cache = loaded
    _settings_cache_loaded_at = now
    _settings_cache_ready = True


def invalidate_settings_cache(key=None):
    global _settings_cache_ready, _settings_cache_loaded_at
    with _settings_lock:
        if key is None:
            _settings_cache.clear()
            _settings_cache_ready = False
            _settings_cache_loaded_at = 0.0
        else:
            _settings_cache.pop(str(key), None)


def get_setting(key: str, default: str = "") -> str:
    with _settings_lock:
        _load_settings_cache_locked()
        if key in _settings_cache:
            val = _settings_cache[key]
            return default if val is None else val
        return default

def _clone_cached_payload(payload):
    return copy.deepcopy(payload)


def get_global_read_cache(key, ttl=GLOBAL_READ_CACHE_TTL_SEC):
    now = time.time()
    with _read_cache_lock:
        entry = _global_read_cache.get(key)
        if entry and (now - float(entry.get("at") or 0)) < ttl:
            return _clone_cached_payload(entry.get("payload"))
    return None


def set_global_read_cache(key, payload):
    with _read_cache_lock:
        _global_read_cache[key] = {"at": time.time(), "payload": _clone_cached_payload(payload)}


def get_user_read_cache(user_id, key, ttl=USER_READ_CACHE_TTL_SEC):
    uid = int(user_id or 0)
    if uid <= 0:
        return None
    now = time.time()
    with _read_cache_lock:
        entry = _user_read_cache.get((uid, key))
        if entry and (now - float(entry.get("at") or 0)) < ttl:
            return _clone_cached_payload(entry.get("payload"))
    return None


def set_user_read_cache(user_id, key, payload):
    uid = int(user_id or 0)
    if uid <= 0:
        return
    with _read_cache_lock:
        _user_read_cache[(uid, key)] = {"at": time.time(), "payload": _clone_cached_payload(payload)}


def invalidate_global_read_cache(*keys):
    with _read_cache_lock:
        if not keys:
            _global_read_cache.clear()
        else:
            for key in keys:
                _global_read_cache.pop(key, None)


def invalidate_user_read_cache(user_id=None, *keys):
    uid = int(user_id or 0) if user_id is not None else 0
    with _read_cache_lock:
        if user_id is None:
            _user_read_cache.clear()
            return
        if not keys:
            stale = [cache_key for cache_key in _user_read_cache if cache_key[0] == uid]
            for cache_key in stale:
                _user_read_cache.pop(cache_key, None)
            return
        for key in keys:
            _user_read_cache.pop((uid, key), None)


def invalidate_all_read_caches(user_id=None):
    invalidate_global_read_cache()
    if user_id is None:
        invalidate_user_read_cache()
    else:
        invalidate_user_read_cache(user_id)
    try:
        growth_features.invalidate_public_settings_cache()
    except Exception:
        pass
    try:
        shop_plus.invalidate_settings_derived_caches()
    except Exception:
        pass


def set_setting(key: str, value: str):
    db_exec("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?,?,?)",
            (key, value, created_at_now()))
    with _settings_lock:
        if not _settings_cache_ready:
            _load_settings_cache_locked(force=True)
        _settings_cache[str(key)] = "" if value is None else str(value)
    invalidate_global_read_cache()
    try:
        growth_features.invalidate_public_settings_cache()
    except Exception:
        pass
    try:
        shop_plus.invalidate_settings_derived_caches()
    except Exception:
        pass
    if key in _PRICE_SETTING_KEYS:
        invalidate_prices_cache()

def get_active_sale():
    val = get_setting("active_sale")
    if not val:
        return None
    try:
        import json as _json
        sale = _json.loads(val)
        expires = (sale.get("expires") or "").strip()
        if expires and created_at_now()[:16] > expires:
            return None
        return sale
    except:
        return None

def get_pack_category(pack):
    if gift_certificates.is_gift_cert_pack(pack): return "gift_cert"
    if pack in PACKS: return "uc"
    if pack in PRIME_PACKS: return "prime"
    if pack in PRIME_PLUS_PACKS: return "prime_plus"
    if pack in RISE_PACKS: return "rise"
    if pack in RP_PACKS: return "rp"
    if pack in BONUS_PASS_PACKS: return "bonus_pass"
    if pack in VIP_PACKS: return "vip"
    if pack in TG_GIFTS: return "gifts"
    return "other"

def get_effective_price(pack):
    base = get_pack_price(pack)
    sale = get_active_sale()
    price = base
    if sale:
        cats = sale.get("categories", [])
        if "all" in cats or get_pack_category(pack) in cats:
            pct = int(sale.get("pct", 0))
            if pct > 0:
                price = max(1, int(base * (100 - pct) / 100))
    return shop_plus.apply_happy_hour_price(pack, price)

def get_stars_rate() -> float:
    v = get_setting("stars_rate") or get_setting("tg_stars_rate")
    try:
        return float(v) if v else STARS_RATE_DEFAULT
    except Exception:
        return STARS_RATE_DEFAULT

def get_stars_min() -> int:
    raw = get_setting("tg_stars_min", str(STARS_MIN_DEFAULT))
    try:
        value = int(float(str(raw).replace(",", ".")))
        return value if value >= 1 else STARS_MIN_DEFAULT
    except Exception:
        return STARS_MIN_DEFAULT

def get_stars_max() -> int:
    raw = get_setting("tg_stars_max", str(STARS_MAX_DEFAULT))
    try:
        value = int(float(str(raw).replace(",", ".")))
        lo = get_stars_min()
        return value if value >= lo else max(lo, STARS_MAX_DEFAULT)
    except Exception:
        return STARS_MAX_DEFAULT

def get_paid_wheel_price() -> int:
    raw = get_setting("paid_wheel_price", str(PAID_WHEEL_PRICE_DEFAULT))
    try:
        value = int(float(str(raw).replace(",", ".")))
        return value if value >= 1 else PAID_WHEEL_PRICE_DEFAULT
    except Exception:
        return PAID_WHEEL_PRICE_DEFAULT

def strip_pack_display_name(name: str) -> str:
    text = str(name or "").strip()
    return _PACK_PRICE_SUFFIX_RE.sub("", text).strip() or text

def _price_drop_checks_block_http():
    """Keep price-drop checks synchronous in tests and when a stub notifier is installed."""
    if str(os.environ.get("GROWTH_SYNC_PRICE_DROPS") or "").strip() == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "pytest" in sys.modules:
        return True
    try:
        if growth_features._ctx.get("telegram_sender"):
            return True
    except Exception:
        pass
    return False


def _run_price_drop_check():
    try:
        growth_features.check_and_notify_price_drops()
    except Exception as drop_exc:
        logging.warning(f"price drop check failed: {drop_exc}")


def trigger_price_drop_check_async():
    """Run price-drop notifications without blocking the admin HTTP response in production."""
    if _price_drop_checks_block_http():
        _run_price_drop_check()
        return
    threading.Thread(target=_run_price_drop_check, daemon=True, name="price-drop-check").start()


def notify_price_drops_now():
    trigger_price_drop_check_async()

def order_amount_or_current_price(amount, pack):
    try:
        if amount is None or str(amount).strip() == "":
            stored = 0
        else:
            stored = int(float(str(amount).replace(",", ".")))
    except Exception:
        stored = 0
    if stored > 0:
        return stored
    try:
        return int(get_pack_price(pack) or 0)
    except Exception:
        return 0

DISCONTINUED_TG_GIFT_ERROR = "Старі подарки Telegram більше не продаються"


def is_discontinued_tg_gift(pack) -> bool:
    return str(pack or "").strip() in TG_GIFTS


def is_sellable_cart_pack(pack) -> bool:
    name = str(pack or "").strip()
    return bool(name) and name in ALL_PACKS and not is_discontinued_tg_gift(name)


def purge_discontinued_tg_gifts_from_cart() -> int:
    """Remove leftover discontinued Telegram gift rows from carts. Orders stay untouched."""
    names = tuple(TG_GIFTS.keys())
    if not names:
        return 0
    placeholders = ",".join("?" for _ in names)
    try:
        result = db_exec(f"DELETE FROM cart WHERE pack IN ({placeholders})", names)
        deleted = max(0, _exec_rowcount(result))
    except Exception as exc:
        logging.warning("failed to purge discontinued gift cart rows: %s", exc)
        return 0
    if deleted:
        try:
            invalidate_all_read_caches()
        except Exception:
            pass
    return deleted


def sellable_cart_count(user_id) -> int:
    rows = db_query("SELECT pack FROM cart WHERE user_id=?", (user_id,)) or []
    return sum(1 for row in rows if is_sellable_cart_pack(row[0]))


def get_premium_packs() -> list:
    result = []
    for p in PREMIUM_PACKS_BASE:
        v = get_setting(f"{p['id']}_price")
        price = int(v) if v and v.isdigit() else p["price"]
        result.append({**p, "price": price})
    return result


def fragment_auto_price_enabled() -> bool:
    return str(get_setting("fragment_auto_price_enabled", "0") or "0").strip() in ("1", "true", "yes", "on")


def fragment_markup_pct() -> float:
    raw = get_setting("fragment_markup_pct", "0")
    try:
        value = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        value = 0.0
    if value < 0:
        return 0.0
    if value > 500:
        return 500.0
    return value


def _fragment_markup_multiplier() -> float:
    return 1.0 + (fragment_markup_pct() / 100.0)


def get_effective_stars_rate() -> float:
    manual = get_stars_rate()
    if not fragment_auto_price_enabled():
        return manual
    try:
        snap = fragment_prices.fetch_fragment_prices()
        usd_per_star = ((snap.get("stars") or {}).get("usd_per_star")) if snap.get("fragment_available") else None
        usdt = crypto_rates.get_usdt_uah()
        if usd_per_star and usdt.get("available"):
            rate = float(usd_per_star) * float(usdt["rate"]) * _fragment_markup_multiplier()
            if rate > 0:
                return round(rate, 4)
    except Exception as exc:
        logging.info("fragment stars auto-price fallback: %s", exc)
    return manual


def get_effective_premium_packs() -> list:
    manual = get_premium_packs()
    if not fragment_auto_price_enabled():
        return manual
    try:
        snap = fragment_prices.fetch_fragment_prices()
        usdt = crypto_rates.get_usdt_uah()
        if not snap.get("fragment_available") or not usdt.get("available"):
            return manual
        premium = snap.get("premium") or {}
        month_by_id = {"prem_3m": "3", "prem_6m": "6", "prem_12m": "12"}
        result = []
        for pack in manual:
            months = month_by_id.get(pack["id"])
            frag = premium.get(months) if months else None
            usd = float((frag or {}).get("usd") or 0)
            if usd > 0:
                price = int(math.ceil(usd * float(usdt["rate"]) * _fragment_markup_multiplier()))
                result.append({**pack, "price": max(1, price), "fragment_usd": usd})
            else:
                result.append(pack)
        return result
    except Exception as exc:
        logging.info("fragment premium auto-price fallback: %s", exc)
        return manual


def resolve_tg_order_price(pack: str):
    """Authoritative Telegram Stars / Premium price from live settings."""
    pack = str(pack or "").strip()
    if not pack:
        return {"ok": False, "error": "Відсутні дані"}
    if is_discontinued_tg_gift(pack):
        return {"ok": False, "error": DISCONTINUED_TG_GIFT_ERROR}
    for prem in get_effective_premium_packs():
        if pack == prem["label"] or pack == prem["id"]:
            months = {"prem_3m": 3, "prem_6m": 6, "prem_12m": 12}.get(prem["id"], 0)
            return {
                "ok": True,
                "amount": int(prem["price"]),
                "kind": "premium",
                "pack": prem["label"],
                "premium_months": months,
            }
    match = _STARS_PACK_RE.search(pack)
    if match:
        stars = int(match.group(1))
        lo, hi = get_stars_min(), get_stars_max()
        if stars < lo or stars > hi:
            return {"ok": False, "error": f"Кількість зірок має бути від {lo} до {hi}"}
        amount = int(math.ceil(stars * get_effective_stars_rate()))
        if amount < 1:
            return {"ok": False, "error": "Невірна сума"}
        return {"ok": True, "amount": amount, "kind": "stars", "pack": pack, "stars": stars}
    return {"ok": False, "error": "Невідомий пакет"}

logging.basicConfig(level=logging.INFO)

# --- DATABASE CONNECTION (SQLite or PostgreSQL via DATABASE_URL) ---
conn, DB_TYPE = get_connection()
db_lock = threading.Lock()

if DB_TYPE == 'sqlite':
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.commit()
    DB_PATH = conn.execute("PRAGMA database_list").fetchone()[2] if hasattr(conn, 'execute') else "bot.db"
else:
    DB_PATH = "postgresql (DATABASE_URL)"

class _DbExecResult:
    def __init__(self, lastrowid=None, rowcount=-1):
        self.lastrowid = lastrowid
        self.rowcount = rowcount


def _revive_shared_conn_locked(force=False):
    """Reconnect the process-wide PostgreSQL handle. Caller must hold db_lock."""
    if DB_TYPE != "postgres" or conn is None:
        return
    revive_pg_wrapper(conn, ping=bool(force))


def _run_on_shared_conn(kind, sql, params=()):
    """
    Run a statement on the shared connection.
    Used for SQLite and as a PostgreSQL fallback when the pool is unavailable.
    Reconnects a closed/stale Neon handle instead of raising InterfaceError.
    """
    last_exc = None
    attempts = 2 if DB_TYPE == "postgres" else 1
    for attempt in range(attempts):
        with db_lock:
            try:
                if DB_TYPE == "postgres":
                    _revive_shared_conn_locked(force=(attempt > 0))
                cur = conn.cursor()
                cur.execute(sql, params)
                if kind == "exec":
                    conn.commit()
                    return cur
                if kind == "one":
                    return cur.fetchone()
                return cur.fetchall()
            except Exception as exc:
                last_exc = exc
                try:
                    conn.rollback()
                except Exception:
                    pass
                if not (DB_TYPE == "postgres" and is_pg_disconnect_error(exc) and attempt == 0):
                    raise
        # Drop the lock before retrying so a reconnect can proceed cleanly.
    raise last_exc


def _sqlite_db_exec(sql, params=()):
    result = _run_on_shared_conn("exec", sql, params)
    return result


def _sqlite_db_query(sql, params=()):
    return _run_on_shared_conn("query", sql, params)


def _sqlite_db_query_one(sql, params=()):
    return _run_on_shared_conn("one", sql, params)


def _pg_shared_fallback(kind, sql, params=()):
    """Last-resort shared connection path after the pool wait timed out."""
    if kind == "exec":
        result = _sqlite_db_exec(sql, params)
        return _DbExecResult(getattr(result, "lastrowid", None), getattr(result, "rowcount", -1))
    if kind == "one":
        return _sqlite_db_query_one(sql, params)
    return _sqlite_db_query(sql, params)


def _pg_run(kind, sql, params=()):
    last_exc = None
    read_only = kind in ("one", "query")
    for attempt in range(2):
        wrapper = None
        borrowed = False
        raw = None
        try:
            wrapper, borrowed = borrow_pg_connection()
            if wrapper is None:
                return _pg_shared_fallback(kind, sql, params)
            raw = getattr(wrapper, "_conn", None)
            if raw is not None:
                # Reads skip the extra ROLLBACK round-trip; writes keep a transaction.
                raw.autocommit = True if read_only else False
            cur = wrapper.cursor()
            cur.execute(sql, params)
            if kind == "exec":
                wrapper.commit()
                return _DbExecResult(getattr(cur, "lastrowid", None), getattr(cur, "rowcount", -1))
            if kind == "one":
                row = cur.fetchone()
                if not read_only or raw is None or not getattr(raw, "autocommit", False):
                    try:
                        wrapper.rollback()
                    except Exception:
                        pass
                return row
            rows = cur.fetchall()
            if not read_only or raw is None or not getattr(raw, "autocommit", False):
                try:
                    wrapper.rollback()
                except Exception:
                    pass
            return rows
        except Exception as exc:
            last_exc = exc
            if wrapper is not None and not (read_only and raw is not None and getattr(raw, "autocommit", False)):
                try:
                    wrapper.rollback()
                except Exception:
                    pass
            if borrowed and wrapper is not None and is_pg_disconnect_error(exc) and attempt == 0:
                return_pg_connection(wrapper, close=True)
                wrapper = None
                borrowed = False
                continue
            raise
        finally:
            if raw is not None:
                try:
                    raw.autocommit = False
                except Exception:
                    pass
            if borrowed and wrapper is not None:
                return_pg_connection(wrapper, close=False)
    raise last_exc


def db_exec(sql, params=()):
    if DB_TYPE == "postgres":
        return _pg_run("exec", sql, params)
    return _sqlite_db_exec(sql, params)


def _exec_rowcount(result):
    try:
        return int(getattr(result, "rowcount", -1))
    except (TypeError, ValueError):
        return -1

def db_query(sql, params=()):
    if DB_TYPE == "postgres":
        return _pg_run("query", sql, params)
    return _sqlite_db_query(sql, params)

def db_query_one(sql, params=()):
    if DB_TYPE == "postgres":
        return _pg_run("one", sql, params)
    return _sqlite_db_query_one(sql, params)


def db_in_transaction(callback):
    """Run callback(exec, query_one, query) in one committed transaction."""
    if DB_TYPE == "postgres":
        wrapper = None
        borrowed = False
        try:
            wrapper, borrowed = borrow_pg_connection()
            if wrapper is None:
                with db_lock:
                    try:
                        def _exec(sql, params=()):
                            cur = conn.cursor()
                            cur.execute(sql, params)
                            return cur

                        def _one(sql, params=()):
                            cur = conn.cursor()
                            cur.execute(sql, params)
                            return cur.fetchone()

                        def _all(sql, params=()):
                            cur = conn.cursor()
                            cur.execute(sql, params)
                            return cur.fetchall()

                        result = callback(_exec, _one, _all)
                        conn.commit()
                        return result
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
            raw = getattr(wrapper, "_conn", None)
            if raw is not None:
                raw.autocommit = False

            def _exec(sql, params=()):
                cur = wrapper.cursor()
                cur.execute(sql, params)
                return cur

            def _one(sql, params=()):
                cur = wrapper.cursor()
                cur.execute(sql, params)
                return cur.fetchone()

            def _all(sql, params=()):
                cur = wrapper.cursor()
                cur.execute(sql, params)
                return cur.fetchall()

            result = callback(_exec, _one, _all)
            wrapper.commit()
            return result
        except Exception:
            if wrapper is not None:
                try:
                    wrapper.rollback()
                except Exception:
                    pass
            raise
        finally:
            if borrowed and wrapper is not None:
                return_pg_connection(wrapper, close=False)
    with db_lock:
        try:
            def _exec(sql, params=()):
                cur = conn.cursor()
                cur.execute(sql, params)
                return cur

            def _one(sql, params=()):
                cur = conn.cursor()
                cur.execute(sql, params)
                return cur.fetchone()

            def _all(sql, params=()):
                cur = conn.cursor()
                cur.execute(sql, params)
                return cur.fetchall()

            result = callback(_exec, _one, _all)
            conn.commit()
            return result
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

# --- ІНІЦІАЛІЗАЦІЯ ТАБЛИЦЬ ---
def _migration_id_type():
    """Telegram user/chat/admin IDs exceed 32-bit INTEGER on modern accounts."""
    return "BIGINT" if USE_POSTGRES else "INTEGER"


def _migration_execute(connection, sql, optional=False):
    """Run one DDL statement and keep the transaction usable after errors."""
    try:
        cur = connection.cursor()
        cur.execute(sql)
        connection.commit()
        return True
    except Exception as exc:
        try:
            connection.rollback()
        except Exception:
            pass
        if optional:
            logging.warning("migration skipped: %s (%s)", sql.split("(")[0].strip()[:120], exc)
            return False
        raise


def _migration_columns(connection, table):
    try:
        return [str(c).lower() for c in get_table_columns(connection, table)]
    except Exception as exc:
        logging.warning("migration column lookup failed for %s: %s", table, exc)
        try:
            connection.rollback()
        except Exception:
            pass
        return []


def _migration_add_column(connection, table, column, decl):
    cols = _migration_columns(connection, table)
    if column.lower() in cols:
        return
    _migration_execute(
        connection,
        f"ALTER TABLE {table} ADD COLUMN {column} {decl}",
        optional=True,
    )


def run_migrations(connection):
    id_type = _migration_id_type()
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS orders (id TEXT, user TEXT, pack TEXT, status TEXT, chat_id {id_type}, player_id TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS admins (id {id_type} PRIMARY KEY)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS reviews (user TEXT, text TEXT)")
    for _col in ["created_at", "completed_at", "amount", "payment", "player_nick"]:
        _migration_add_column(connection, "orders", _col, "TEXT")
    _migration_execute(connection, "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_id ON orders(id)", optional=True)
    _migration_execute(connection, "DROP INDEX IF EXISTS idx_reviews_unique", optional=True)
    _migration_execute(connection, "DROP INDEX IF EXISTS idx_reviews_user", optional=True)
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS referrals (referrer_id {id_type}, referred_id {id_type} PRIMARY KEY, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS ref_discounts (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, created_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS promo_codes (code TEXT PRIMARY KEY, bonus_type TEXT, bonus_value INTEGER, uses_left INTEGER DEFAULT -1, total_uses INTEGER DEFAULT -1, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_bonuses (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, bonus_type TEXT, bonus_value INTEGER, used INTEGER DEFAULT 0, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS used_promo_codes (user_id {id_type}, code TEXT, PRIMARY KEY (user_id, code))")
    for _col, _def in [("uses_left","INTEGER DEFAULT -1"),("total_uses","INTEGER DEFAULT -1"),("secret","INTEGER DEFAULT 0"),("min_uc","INTEGER DEFAULT 0"),("max_uc","INTEGER DEFAULT 0")]:
        _migration_add_column(connection, "promo_codes", _col, _def)
    for _col, _def in [("min_uc","INTEGER DEFAULT 0"),("max_uc","INTEGER DEFAULT 0")]:
        _migration_add_column(connection, "user_bonuses", _col, _def)
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_achievements (user_id {id_type}, achievement_id TEXT, granted_at TEXT, PRIMARY KEY (user_id, achievement_id))")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_points (user_id {id_type} PRIMARY KEY, points INTEGER DEFAULT 0)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_points_tx (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, delta INTEGER, reason TEXT, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS wheel_data (user_id {id_type} PRIMARY KEY, last_free_spin TEXT, consecutive_losses INTEGER DEFAULT 0, paid_spin_count INTEGER DEFAULT 0)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS pending_wheel_spins (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, username TEXT, created_at TEXT, status TEXT DEFAULT 'pending', prize_id TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_profile (user_id {id_type} PRIMARY KEY, first_seen TEXT, last_seen TEXT, consecutive_days INTEGER DEFAULT 0, last_login_date TEXT, username TEXT)")
    _migration_add_column(connection, "user_profile", "username", "TEXT")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS known_users (user_id {id_type} PRIMARY KEY, username TEXT, updated_at TEXT)")
    _migration_execute(connection, "CREATE INDEX IF NOT EXISTS idx_known_users_username ON known_users(username)", optional=True)
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS price_overrides (pack_name TEXT PRIMARY KEY, price INTEGER, updated_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS points_price_overrides (item_id TEXT PRIMARY KEY, cost INTEGER, updated_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS custom_points_items (id TEXT PRIMARY KEY, name TEXT, cost INTEGER, bonus_type TEXT, created_at TEXT)")
    _migration_add_column(connection, "orders", "notified_admin", "INTEGER DEFAULT 0")
    _migration_add_column(connection, "orders", "payment_bank", "TEXT")
    _migration_add_column(connection, "orders", "monobank_tx_id", "TEXT")
    _migration_add_column(connection, "orders", "fazercards_order_id", "TEXT")
    _migration_add_column(connection, "orders", "fazercards_status", "TEXT")
    _migration_add_column(connection, "orders", "payment_verified", "INTEGER DEFAULT 0")
    # One Monobank transaction may confirm at most one order. If historical
    # duplicates exist the index is skipped (logged) and the code-level
    # SELECT + atomic UPDATE check still blocks reuse.
    _migration_execute(
        connection,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_monobank_tx_id_unique ON orders (monobank_tx_id) "
        "WHERE monobank_tx_id IS NOT NULL AND monobank_tx_id != ''",
        optional=True,
    )
    _migration_execute(
        connection,
        "CREATE TABLE IF NOT EXISTS telegram_star_charges (charge_id TEXT PRIMARY KEY, user_id TEXT, payload TEXT, amount INTEGER, created_at TEXT)",
        optional=True,
    )
    _migration_add_column(connection, "orders", "auto_delivered", "INTEGER DEFAULT 0")
    _migration_add_column(connection, "orders", "bonus_id", "INTEGER")
    _migration_add_column(connection, "orders", "ref_discount_used", "INTEGER DEFAULT 0")
    _migration_add_column(connection, "orders", "review_discount_used", "INTEGER DEFAULT 0")
    # 1% single-use discount for leaving a review (never stacks: available is 0/1).
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS review_discounts (user_id {id_type} PRIMARY KEY, available INTEGER DEFAULT 0, pct INTEGER DEFAULT 1, updated_at TEXT)")
    # One reward per completed order: grant_key is the completed order that backs the review.
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS review_discount_grants (user_id {id_type}, grant_key TEXT, created_at TEXT, PRIMARY KEY (user_id, grant_key))")
    _migration_add_column(connection, "orders", "points_used", "INTEGER DEFAULT 0")
    _migration_add_column(connection, "orders", "refunded", "INTEGER DEFAULT 0")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS banned_users (user_id {id_type} PRIMARY KEY, reason TEXT, banned_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS cart (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, pack TEXT, added_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, chat_id {id_type}, username TEXT, category TEXT, message TEXT, status TEXT DEFAULT 'open', admin_reply TEXT, created_at TEXT, replied_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS ticket_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER, sender TEXT, message TEXT, created_at TEXT)")
    _migration_add_column(connection, "tickets", "rating", "INTEGER")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, type TEXT, message TEXT, read INTEGER DEFAULT 0, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS ai_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, message TEXT, topic TEXT, created_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS security_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, ip TEXT, path TEXT, event TEXT, detail TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS admin_action_log (id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id {id_type}, action TEXT, detail TEXT, ts TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS fake_pay_log (user_id {id_type} PRIMARY KEY, count INTEGER DEFAULT 0, last_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS donations (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, username TEXT, amount INTEGER, method TEXT, status TEXT DEFAULT 'pending', created_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS payment_cards (id INTEGER PRIMARY KEY AUTOINCREMENT, bank_name TEXT, card_number TEXT, is_active INTEGER DEFAULT 1, added_at TEXT)")
    _migration_add_column(connection, "payment_cards", "holder_name", "TEXT")
    _migration_add_column(connection, "payment_cards", "note", "TEXT")
    _migration_add_column(connection, "orders", "payment_card_id", "TEXT")
    _migration_add_column(connection, "orders", "payment_card_label", "TEXT")
    _migration_add_column(connection, "orders", "receipt_url", "TEXT")
    _migration_add_column(connection, "orders", "receipt_id", "TEXT")
    _migration_add_column(connection, "orders", "referral_paid_uah", "REAL DEFAULT 0")
    _migration_add_column(connection, "orders", "original_amount", "REAL DEFAULT 0")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS crypto_wallets (code TEXT PRIMARY KEY, address TEXT, memo TEXT, enabled INTEGER DEFAULT 0, updated_at TEXT)")
    _migration_execute(connection, "INSERT OR IGNORE INTO crypto_wallets (code, address, memo, enabled, updated_at) VALUES ('GRAM','','',0,'')", optional=True)
    _migration_execute(connection, "INSERT OR IGNORE INTO crypto_wallets (code, address, memo, enabled, updated_at) VALUES ('USDT_TON','','',0,'')", optional=True)
    _migration_add_column(connection, "orders", "payment_method", "TEXT")
    _migration_add_column(connection, "orders", "crypto_currency", "TEXT")
    _migration_add_column(connection, "orders", "crypto_amount", "TEXT")
    _migration_add_column(connection, "orders", "crypto_rate_uah", "TEXT")
    _migration_add_column(connection, "orders", "crypto_wallet_address", "TEXT")
    _migration_add_column(connection, "orders", "crypto_tx_hash", "TEXT")
    _migration_add_column(connection, "orders", "crypto_memo", "TEXT")
    _migration_execute(
        connection,
        "CREATE TABLE IF NOT EXISTS crypto_verified_txs (tx_hash TEXT PRIMARY KEY, order_id TEXT UNIQUE NOT NULL, currency TEXT, amount TEXT, verified_at TEXT)",
        optional=True,
    )
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS order_receipts (id TEXT PRIMARY KEY, user_id {id_type}, mime TEXT, image_b64 TEXT, created_at TEXT)")
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS hidden_points_items (item_id TEXT PRIMARY KEY)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS referral_balances (user_id {id_type} PRIMARY KEY, balance_uah REAL DEFAULT 0, total_earned_uah REAL DEFAULT 0, total_withdrawn_uah REAL DEFAULT 0, updated_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS referral_earnings (order_id TEXT PRIMARY KEY, referred_id {id_type}, referrer_id {id_type}, order_amount REAL DEFAULT 0, margin_uah REAL DEFAULT 0, reward_uah REAL DEFAULT 0, owner_net_uah REAL DEFAULT 0, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS referral_withdrawals (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, amount_uah REAL, card_number TEXT, status TEXT DEFAULT 'pending', created_at TEXT, processed_at TEXT, admin_id {id_type})")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS referral_withdraw_awaiting (user_id {id_type} PRIMARY KEY, created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS saved_player_ids (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, player_id TEXT, label TEXT, last_used_at TEXT, created_at TEXT)")
    _migration_execute(connection, "CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_player_user_pid ON saved_player_ids(user_id, player_id)", optional=True)
    _migration_execute(connection, "CREATE TABLE IF NOT EXISTS order_gifts (order_id TEXT PRIMARY KEY, is_gift INTEGER DEFAULT 1, gift_note TEXT DEFAULT '', created_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS price_alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id {id_type}, alert_type TEXT, pack_key TEXT, baseline_price REAL DEFAULT 0, active INTEGER DEFAULT 1, created_at TEXT, last_notified_at TEXT)")
    _migration_execute(connection, "CREATE UNIQUE INDEX IF NOT EXISTS idx_price_alerts_user_type_pack ON price_alerts(user_id, alert_type, pack_key)", optional=True)
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS user_languages (user_id {id_type} PRIMARY KEY, lang TEXT DEFAULT 'uk', updated_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS gift_certificates (code TEXT PRIMARY KEY, amount_uah REAL NOT NULL, buyer_id {id_type}, order_id TEXT UNIQUE NOT NULL, status TEXT DEFAULT 'active', created_at TEXT, expires_at TEXT, redeemed_by {id_type}, redeemed_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS gift_balances (user_id {id_type} PRIMARY KEY, balance_uah REAL DEFAULT 0, updated_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS gift_order_holds (order_id TEXT PRIMARY KEY, user_id {id_type}, amount_uah REAL, status TEXT DEFAULT 'held', created_at TEXT, refunded_at TEXT)")
    _migration_execute(connection, f"CREATE TABLE IF NOT EXISTS gift_redeem_attempts (user_id {id_type} PRIMARY KEY, fail_count INTEGER DEFAULT 0, window_start TEXT, paused_until TEXT)")
    _migration_execute(connection, "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_certificates_order ON gift_certificates(order_id)", optional=True)
    _migration_add_column(connection, "orders", "gift_paid_uah", "REAL DEFAULT 0")
    try:
        fragment_delivery.ensure_schema(
            connection, lambda c, sql: _migration_execute(c, sql, optional=True)
        )
    except Exception as exc:
        logging.warning("fragment delivery schema skipped: %s", exc)
    connection.commit()
    try:
        upgrade_telegram_id_columns_to_bigint(connection)
    except Exception as exc:
        logging.warning("telegram id BIGINT migration failed: %s", exc)
        try:
            connection.rollback()
        except Exception:
            pass

run_migrations(conn)


def _fragment_notify_buyer(chat_id, item):
    if item.get("kind") == "premium":
        text = i18n.tu(chat_id, "fragment_premium_delivered", months=item.get("months"))
    else:
        text = i18n.tu(chat_id, "fragment_stars_delivered", stars=item.get("stars"))
    _send_tg_message(chat_id, text)
    try:
        push_notification(chat_id, "order_done", text)
    except Exception:
        pass


def _fragment_complete_order(order_id, chat_id, pack):
    """Mark an auto-delivered Stars/Premium order done and grant completion rewards once."""
    cur = db_exec(
        "UPDATE orders SET status='done', completed_at=?, auto_delivered=1 WHERE id=? AND status IN ('pending', 'processing')",
        (created_at_now(), order_id),
    )
    if _exec_rowcount(cur) != 1:
        return
    amount_row = db_query_one("SELECT amount FROM orders WHERE id=?", (order_id,))
    amount = amount_row[0] if amount_row else 0
    try:
        growth_features.process_completed_order_rewards(order_id, chat_id, amount)
    except Exception as exc:
        logging.warning("fragment rewards hook failed: %s", exc)
    try:
        shop_plus.on_order_completed(order_id, chat_id, amount, pack, send_share=False)
    except Exception as exc:
        logging.warning("fragment shop_plus hook failed: %s", exc)
    try:
        check_achievements(chat_id)
    except Exception:
        pass
    try:
        invalidate_user_read_cache(chat_id)
    except Exception:
        pass


fragment_delivery.configure(
    db_exec=db_exec,
    db_query=db_query,
    db_query_one=db_query_one,
    get_setting=get_setting,
    set_setting=set_setting,
    now=lambda: created_at_now(),
    notify_admin=lambda text: _send_tg_message_async(MY_ID, text),
    notify_buyer=_fragment_notify_buyer,
    complete_order=_fragment_complete_order,
)
fragment_delivery.recover_interrupted()

owner_alerts.configure(
    db_exec=db_exec,
    db_query=db_query,
    db_query_one=db_query_one,
    set_setting=set_setting,
    owner_id=MY_ID,
)
fragment_delivery.configure(on_insufficient_balance=owner_alerts.on_insufficient_balance)

def _ensure_reviews_id_column():
    """PostgreSQL has no SQLite rowid; give reviews a stable integer id."""
    try:
        cols = [str(c).lower() for c in get_table_columns(conn, "reviews")]
    except Exception as exc:
        logging.warning(f"reviews schema check failed: {exc}")
        try:
            conn.rollback()
        except Exception:
            pass
        return
    if not cols or "id" in cols:
        return
    if DB_TYPE != "postgres":
        return
    try:
        db_exec("ALTER TABLE reviews ADD COLUMN id SERIAL PRIMARY KEY")
        logging.info("Added reviews.id for PostgreSQL")
    except Exception as exc:
        logging.warning(f"Could not add reviews.id: {exc}")

_ensure_reviews_id_column()
try:
    fragment_prices.set_persist_hooks(
        loader=lambda: get_setting("fragment_prices_cache", ""),
        saver=lambda raw: set_setting("fragment_prices_cache", raw),
    )
except Exception as _frag_hook_exc:
    logging.warning("fragment persist hooks failed: %s", _frag_hook_exc)

logging.info(f"База даних: {DB_PATH}")

# --- ТОВАРИ ---
PACKS = {
    "30 UC - 19 грн": 19, "60 UC - 40 грн": 40, "120 UC - 78 грн": 78,
    "180 UC - 111 грн": 111, "325 UC - 195 грн": 195, "660 UC - 389 грн": 389,
    "1800 UC - 960 грн": 960, "3800 UC - 1909 грн": 1909, "8100 UC - 3840 грн": 3840,
    "16200 UC - 7599 грн": 7599, "24300 UC - 11399 грн": 11399, "32400 UC - 15399 грн": 15399,
    "40500 UC - 18999 грн": 18999, "81000 UC - 37900 грн": 37900
}
PRIME_PACKS = {
    "👑 Prime 1 Місяць - 45 грн": 45, "👑 Prime 3 Місяця - 130 грн": 130,
    "👑 Prime 6 Місяців - 250 грн": 250, "👑 Prime 12 Місяців - 500 грн": 500
}
PRIME_PLUS_PACKS = {
    "👑 Prime Plus 1 Місяць - 410 грн": 410, "👑 Prime Plus 3 Місяці - 1200 грн": 1200,
    "👑 Prime Plus 6 Місяців - 2400 грн": 2400, "👑 Prime Plus 12 Місяців - 4730 грн": 4730
}
RISE_PACKS = {
    "⭐️ Набір Підйом 1 (170 UC + 900 AG) - 39 грн": 39,
    "⭐️ Набір Підйом 2 (180 UC + 9 міні матеріалів) - 119 грн": 119,
    "⭐️ Набір Підйом 3 (300 UC + 79 міні емблем) - 199 грн": 199,
}
RP_PACKS = dict(shop_plus.RP_PACKS)
BONUS_PASS_PACKS = dict(shop_plus.BONUS_PASS_PACKS)
VIP_PACKS = dict(shop_plus.VIP_PACKS)
# Historical names only: old Telegram gifts are no longer sold, but completed/canceled
# orders in the DB may still reference these pack names.
TG_GIFTS = {
    "🐣 Пасхальний": 50, "🎉 1 Квітня": 50, "🍀 Патрика": 50, "🌸 8 Березня": 50,
    "❤️ Валентина": 50, "💝 Серце Валентина": 50, "🧸 Новорічний": 50, "🎄 Ялинка Новорічна": 50,
}
GIFT_PACKS = TG_GIFTS
ALL_PACKS = {**PACKS, **PRIME_PACKS, **PRIME_PLUS_PACKS, **RISE_PACKS, **RP_PACKS, **BONUS_PASS_PACKS, **VIP_PACKS}
PUBG_PACKS = {**PACKS, **PRIME_PACKS, **PRIME_PLUS_PACKS, **RISE_PACKS, **RP_PACKS, **BONUS_PASS_PACKS}
SMALL_UC = set(list(PACKS.keys())[:6])
MEDIUM_UC = set(list(PACKS.keys())[6:9])

BONUS_TYPES = {
    "free_uc_30":        "🎁 30 UC безкоштовно на акаунт",
    "free_uc_60":        "🎁 60 UC безкоштовно на акаунт",
    "free_uc_120":       "🎁 120 UC безкоштовно на акаунт",
    "discount_small_5":  "Знижка 5% на малі UC паки (30–660 UC)",
    "discount_small_4":  "Знижка 4% на малі UC паки (30–660 UC)",
    "discount_small_3":  "Знижка 3% на малі UC паки (30–660 UC)",
    "discount_small_2":  "Знижка 2% на малі UC паки (30–660 UC)",
    "discount_small_1":  "Знижка 1% на малі UC паки (30–660 UC)",
    "discount_medium_2": "Знижка 2% на середні UC паки (1800–8100 UC)",
    "discount_medium_1": "Знижка 1% на середні UC паки (1800–8100 UC)",
    "points_50":         "🪙 50 балів",
    "points_100":        "🪙 100 балів",
    "points_200":        "💰 200 балів",
    "points_500":        "💰 500 балів",
    "extra_spin":        "🎰 Повторний прокрут рулетки",
    "stars_50_prize":    "⭐ 50 Telegram Stars на акаунт",
    "stars_100_prize":   "⭐ 100 Telegram Stars на акаунт",
    "stars_150_prize":   "⭐ 150 Telegram Stars на акаунт",
    "stars_200_prize":   "⭐ 200 Telegram Stars на акаунт",
}

# --- ДОСЯГНЕННЯ ---
ACHIEVEMENTS = {
    "novice":       {"emoji":"🟢","name":"Новачок","desc":"Ти зробив перший крок у світ UC 😄","hint":"Зробити першу покупку.","manual":0},
    "regular":      {"emoji":"🔥","name":"Постійник","desc":"Ти вже своя людина в шопі.","hint":"Зробити 5 покупок.","manual":0},
    "vip":          {"emoji":"👑","name":"VIP Клієнт","desc":"Ти занадто часто тут з'являєшся 😄","hint":"Зробити 15 покупок.","manual":0},
    "whale":        {"emoji":"🐋","name":"Кит","desc":"Nezuko тебе любить.","hint":"Витратити 1000 грн в боті.","manual":0},
    "night_owl":    {"emoji":"🌙","name":"Нічний житель","desc":"Справжні донатери не сплять вночі.","hint":"Зробити замовлення після 00:00 до 06:00.","manual":0},
    "early_bird":   {"emoji":"☀️","name":"Ранній гравець","desc":"Поки всі сплять — ти вже фармиш UC.","hint":"Зробити покупку о 07:00–08:00.","manual":0},
    "lucky":        {"emoji":"🎰","name":"Улюбленець удачі","desc":"Колесо фортуни сьогодні було на твоєму боці.","hint":"Вибити рідкісний приз із колеса.","manual":0},
    "unlucky":      {"emoji":"💀","name":"Невдаха","desc":"Іноді удача йде у відпустку…","hint":"3 рази підряд програти в колесі.","manual":0},
    "bonus_hunter": {"emoji":"🎁","name":"Мисливець за бонусами","desc":"Ти не пропускаєш жодного бонусу.","hint":"Активувати 5 промокодів.","manual":0},
    "secret_seeker":{"emoji":"🕵️","name":"Шукач секретів","desc":"Ти вмієш знаходити те, чого інші не бачать.","hint":"Знайти прихований промокод.","manual":0},
    "recruiter":    {"emoji":"📢","name":"Рекламщик","desc":"Ти приводиш нових людей у шоп.","hint":"Запросити 10 друзів.","manual":0},
    "magnet":       {"emoji":"🧲","name":"Магніт для людей","desc":"Люди приходять за твоїм посиланням знову і знову.","hint":"Запросити 20 друзів.","manual":0},
    "loyal":        {"emoji":"🧡","name":"Вірний клієнт","desc":"Ти залишаєшся з шопом довгий час.","hint":"Бути зареєстрованим більше місяця.","manual":0},
    "daily7":       {"emoji":"📆","name":"Щоденний","desc":"Ти майже живеш у боті 😄","hint":"Заходити 7 днів підряд.","manual":0},
    "flash":        {"emoji":"⚡","name":"Швидкий як флешка","desc":"Ти оформлюєш замовлення швидше за всіх.","hint":"Зробити покупку одразу після входу в міні апп.","manual":0},
    "legend":       {"emoji":"🏆","name":"Легенда шопу","desc":"Тебе вже знають усі.","hint":"Отримати Топ 1 в таблиці лідерів.","manual":0},
    "pubg_fan":     {"emoji":"🎮","name":"PUBG Fan","desc":"UC Shop від Nezuko вже частина твого життя.","hint":"Зробити 3 замовлення UC.","manual":0},
    "uc_addict":    {"emoji":"🔥","name":"UC Залежний","desc":"Схоже, без UC ти вже не можеш 😄","hint":"Купити UC 5 разів за один день.","manual":0},
    "precise":      {"emoji":"🎯","name":"Точний постріл","desc":"Ти активуєш промокоди швидше за інших.","hint":"Встигнути використати лімітований промокод.","manual":0},
    "saver":        {"emoji":"🧠","name":"Хитрий","desc":"Ти вмієш економити.","hint":"Використати 10 знижок.","manual":0},
    "gambler":      {"emoji":"🎲","name":"Азартний","desc":"Ти занадто любиш колесо фортуни.","hint":"Прокрутити платне колесо 20 разів.","manual":0},
    "jackpot":      {"emoji":"💎","name":"Джекпот","desc":"Найрідкісніша удача.","hint":"Вибити найрідкісніший приз в колесі.","manual":0},
    "rocket":       {"emoji":"🚀","name":"Ракета","desc":"Ти дуже швидко ростеш.","hint":"Зробити 5 покупок за 1 годину.","manual":0},
    "trusted":      {"emoji":"🛡️","name":"Довірений","desc":"Адміністрація тобі довіряє.","hint":"Призначається адміном.","manual":1},
    "risky":        {"emoji":"😈","name":"Ризиковий","desc":"Ти любиш випробовувати удачу.","hint":"Купити платне колесо 10 разів.","manual":0},
    "old":          {"emoji":"❤️","name":"Олд","desc":"Ти з шопом ще з давніх часів.","hint":"Один із найперших користувачів.","manual":1},
    "secret_ach":   {"emoji":"🔐","name":"Секретне досягнення","desc":"????","hint":"Приховано 😄","manual":0},
    "collector":    {"emoji":"📦","name":"Колекціонер","desc":"Ти зібрав безліч досягнень.","hint":"Отримати 20 досягнень.","manual":0},
    "tester":       {"emoji":"🧪","name":"Тестер","desc":"Ти бачив функції раніше за інших.","hint":"Призначається адміном.","manual":1},
    "danger":       {"emoji":"☢️","name":"Небезпечний донатер","desc":"Твій баланс лякає оточуючих 😄","hint":"Витратити 10000 грн у боті.","manual":0},
    "partner":      {"emoji":"🌐","name":"Партнер","desc":"Ти дуже допоміг власнику магазина.","hint":"Призначається адміном.","manual":1},
}

SPEND_BADGES = [
    (50000, "👑", "Легенда"),
    (15000, "💎", "Алмаз"),
    (5000,  "🥇", "Золото"),
    (2000,  "🥈", "Срібло"),
    (500,   "🥉", "Бронза"),
]

def get_spend_badge(total_spent):
    for threshold, emoji, name in SPEND_BADGES:
        if total_spent >= threshold:
            return {"emoji": emoji, "name": name, "threshold": threshold}
    return None

POINTS_SHOP = [
    {"id":"uc30",       "name":"🎁 30 UC безкоштовно","cost":400,  "bonus_type":"free_uc_30"},
    {"id":"uc60",       "name":"🎁 60 UC безкоштовно","cost":800,  "bonus_type":"free_uc_60"},
    {"id":"disc_s1",    "name":"Знижка 1% (малі паки)","cost":150,  "bonus_type":"discount_small_1"},
    {"id":"disc_s2",    "name":"Знижка 2% (малі паки)","cost":300,  "bonus_type":"discount_small_2"},
    {"id":"disc_m1",    "name":"Знижка 1% (середні паки)","cost":220,  "bonus_type":"discount_medium_1"},
    {"id":"disc_m2",    "name":"Знижка 2% (середні паки)","cost":440,  "bonus_type":"discount_medium_2"},
    {"id":"extra_spin", "name":"Повторний прокрут рулетки","cost":100,  "bonus_type":"extra_spin"},
]

STARS_PACKAGES = [
    {"id": "stars_50",  "stars": 50,  "points": 500,  "label": "50 ⭐ → 500 балів"},
    {"id": "stars_100", "stars": 100, "points": 1100, "label": "100 ⭐ → 1100 балів (+10%)"},
    {"id": "stars_250", "stars": 250, "points": 3000, "label": "250 ⭐ → 3000 балів (+20%)"},
    {"id": "stars_500", "stars": 500, "points": 6500, "label": "500 ⭐ → 6500 балів (+30%)"},
]

FREE_WHEEL_PRIZES = [
    {"id":"nothing", "name":"Нічого","weight":80, "type":"nothing","value":0,   "rarity":"common"},
    {"id":"disc12",  "name":"Знижка 1-2%","weight":10, "type":"random_discount_small","value":0,   "rarity":"rare"},
    {"id":"pts50",   "name":"50 балів","weight":5,  "type":"points","value":50,  "rarity":"rare"},
    {"id":"pts100",  "name":"100 балів","weight":4,  "type":"points","value":100, "rarity":"epic"},
    {"id":"pts200",  "name":"200 балів","weight":1,  "type":"points","value":200, "rarity":"legendary"},
]

PAID_WHEEL_PRIZES = [
    {"id":"nothing", "name":"Нічого","weight":25, "type":"nothing","value":0,   "rarity":"common"},
    {"id":"uc30",    "name":"30 UC","weight":25, "type":"free_uc_30","value":30,  "rarity":"rare"},
    {"id":"uc60",    "name":"60 UC","weight":25, "type":"free_uc_60","value":60,  "rarity":"epic"},
    {"id":"pts500",  "name":"500 балів","weight":25, "type":"points","value":500, "rarity":"legendary"},
]

MAIN_KB = [
    ["🛍 Магазин"],
    ["🏆 Топ донатерів", "🏅 Досягнення"],
    ["🎁 Промокод", "👥 Реферал"],
    ["⭐ Бали за зірки"],
    ["🧮 UC Калькулятор"],
    ["📋 Мої замовлення", "📄 Політика"],
    ["💖 Підтримати бота", "🆘 Підтримка"],
    ["⚙️ Адмін"]
]

DONATE_AMOUNTS = [20, 50, 100, 200, 500]

def get_main_kb(uid):
    kb = list(MAIN_KB)
    extras = []
    if db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='free_uc_120' AND used=0 LIMIT 1", (uid,)):
        extras.append("🎁 120 UC Free")
    if db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='free_uc_60' AND used=0 LIMIT 1", (uid,)):
        extras.append("🎁 60 UC Free")
    if db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='free_uc_30' AND used=0 LIMIT 1", (uid,)):
        extras.append("🎁 30 UC Free")
    if extras:
        kb = [extras] + kb
    _domain = (
        os.getenv("BOT_DOMAIN") or
        os.getenv("REPLIT_DEV_DOMAIN") or
        (os.getenv("REPLIT_DOMAINS", "").split(",")[0].strip() or None) or
        os.getenv("RAILWAY_PUBLIC_DOMAIN") or
        os.getenv("RAILWAY_STATIC_URL", "").replace("https://","").replace("http://","").strip("/") or
        ""
    )
    if _domain:
        kb = [["🌸 Відкрити Mini App"]] + kb
    kb = kb[:-1] + [["🌐 Мова"]] + [kb[-1]]
    try:
        kb = _filter_kb_rows(kb, _hidden_main_labels())
    except Exception as _vis_exc:
        logging.warning("service visibility keyboard filter failed: %s", _vis_exc)
    return i18n.localize_keyboard(kb, i18n.get_user_lang(uid))

SHOP_KB_ROWS = [["💸 Купити UC"], ["👑 Prime", "👑 Prime Plus"], ["⭐️ Набори Підйом"], ["👑 Royal Pass", "🎁 Бонус Пасс"], ["🔙 Назад"]]
SHOP_KB = ReplyKeyboardMarkup(SHOP_KB_ROWS, resize_keyboard=True)

def get_shop_kb(uid):
    rows = SHOP_KB_ROWS
    try:
        rows = _filter_kb_rows(SHOP_KB_ROWS, _hidden_shop_labels())
    except Exception as _vis_exc:
        logging.warning("service visibility shop keyboard filter failed: %s", _vis_exc)
    return ReplyKeyboardMarkup(i18n.localize_keyboard(rows, i18n.get_user_lang(uid)), resize_keyboard=True)
ADMIN_KB = [
    ["📦 Замовлення"],
    ["🌟 Відгуки"],
    ["📊 Статистика"],
    ["🎁 Промокоди"],
    ["🚪 Вийти"]
]

user_states = {}
admin_last_seen = 0.0

_rl_lock = threading.Lock()
_rl_buckets: dict = collections.defaultdict(list)
_rl_admin_fails: dict = collections.defaultdict(list)
_rl_admin_lockout: dict = {}
MAX_POST_BYTES = 512 * 1024
MAX_RECEIPT_POST_BYTES = 3 * 1024 * 1024
MAX_RECEIPT_IMAGE_BYTES = 2 * 1024 * 1024
MAX_CHANNEL_POST_BYTES = 8 * 1024 * 1024
MAX_CHANNEL_PHOTO_BYTES = 6 * 1024 * 1024
RECEIPT_URL_MAX = 500
_MONOBANK_ALIASES = {
    "monobank", "mono", "mono bank", "monobank ua",
    "монобанк", "моно", "карта", "card",
}

_tg_admin_fails: dict = collections.defaultdict(list)
_tg_admin_lockout: dict = {}
TG_ADMIN_MAX_FAILS = 3
TG_ADMIN_LOCKOUT_SEC = 1800

_admin_otp: dict = {}
ADMIN_OTP_TTL = 300

_admin_last_activity: dict = {}
ADMIN_SESSION_TTL = 1800

_admin_sessions: dict = {}
ADMIN_INITDATA_SESSION_TTL = 8 * 3600

_fake_pay_attempts: dict = collections.defaultdict(list)
FAKE_PAY_MAX = 5
FAKE_PAY_WINDOW = 3600

def _generate_otp() -> str:
    return str(secrets.randbelow(900000) + 100000)

def _admin_touch(uid: int):
    _admin_last_activity[uid] = time.time()

def _admin_session_valid(uid: int) -> bool:
    last = _admin_last_activity.get(uid, 0)
    return (time.time() - last) < ADMIN_SESSION_TTL

def _admin_logout(uid: int):
    _admin_last_activity.pop(uid, None)
    _admin_otp.pop(uid, None)

def log_admin_action(admin_id: int, action: str, detail: str = ""):
    try:
        db_exec("INSERT INTO admin_action_log (admin_id, action, detail, ts) VALUES (?,?,?,?)",
                (admin_id, action[:128], detail[:512], created_at_now()))
    except Exception:
        pass

def _check_fake_pay(uid: int) -> bool:
    now = time.time()
    attempts = _fake_pay_attempts[uid]
    attempts[:] = [t for t in attempts if now - t < FAKE_PAY_WINDOW]
    return len(attempts) >= FAKE_PAY_MAX


def _fake_pay_inc(uid: int):
    now = time.time()
    attempts = _fake_pay_attempts[uid]
    attempts[:] = [t for t in attempts if now - t < FAKE_PAY_WINDOW]
    attempts.append(now)


def _fake_pay_reset(uid: int):
    _fake_pay_attempts[uid] = []

def _check_suspicious_player_id(player_id: str, current_uid: int) -> bool:
    rows = db_query("SELECT DISTINCT chat_id FROM orders WHERE player_id=? AND chat_id != ?", (player_id, current_uid))
    return len(rows) >= 2

def _tg_admin_check(uid: int, password: str) -> tuple:
    now = time.time()
    with _rl_lock:
        if uid in _tg_admin_lockout and now < _tg_admin_lockout[uid]:
            wait_min = int((_tg_admin_lockout[uid] - now) / 60) + 1
            return False, f"🚫 Забагато спроб. Заблоковано на {wait_min} хв."
        fails = _tg_admin_fails[uid]
        fails[:] = [t for t in fails if now - t < 3600]
    if not admin_password_configured(ADMIN_PASSWORD):
        return False, "❌ ADMIN_PASSWORD не налаштовано."
    ok = admin_password_matches(password, ADMIN_PASSWORD)
    with _rl_lock:
        if ok:
            _tg_admin_fails[uid] = []
            if uid in _tg_admin_lockout:
                del _tg_admin_lockout[uid]
        else:
            _tg_admin_fails[uid].append(time.time())
            count = len(_tg_admin_fails[uid])
            if count >= TG_ADMIN_MAX_FAILS:
                _tg_admin_lockout[uid] = time.time() + TG_ADMIN_LOCKOUT_SEC
                _tg_admin_fails[uid] = []
                logging.warning(f"[SECURITY] Telegram admin brute-force lockout: uid={uid}")
                return False, f"🚫 Перевищено ліміт спроб. Заблоковано на 30 хвилин."
            remaining = TG_ADMIN_MAX_FAILS - count
            logging.warning(f"[SECURITY] Wrong Telegram admin password: uid={uid}, remaining={remaining}")
            return False, f"❌ Невірний пароль. Залишилось спроб: {remaining}"
    return True, ""

def _rl_allow(key: str, max_calls: int, window_sec: int) -> bool:
    now = time.time()
    with _rl_lock:
        bucket = _rl_buckets[key]
        bucket[:] = [t for t in bucket if now - t < window_sec]
        if len(bucket) >= max_calls:
            return False
        bucket.append(now)
        return True


def reset_rate_limits():
    """Clear in-memory IP/user rate-limit buckets. Used by the unit-test suite."""
    with _rl_lock:
        _rl_buckets.clear()
        _ip_violation_count.clear()
        _ip_blacklist.clear()

def _admin_token_from_request(handler) -> str:
    token = (handler.headers.get(ADMIN_TOKEN_HEADER) or "").strip()
    if token:
        return token
    auth = (handler.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _init_data_from_request(handler, data=None) -> str:
    header = (handler.headers.get(INIT_DATA_HEADER) or "").strip()
    if header:
        return header
    auth = (handler.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("tma "):
        return auth[4:].strip()
    if isinstance(data, dict):
        body_val = str(data.get("init_data") or data.get("initData") or "").strip()
        if body_val:
            return body_val
    return ""


def _require_webapp_user(handler, params=None, data=None):
    init_data = _init_data_from_request(handler, data)
    result = validate_telegram_init_data(init_data, TOKEN)
    if not result.get("ok"):
        return 0, result.get("error") or "unauthorized"
    user_id = int(result["user_id"])
    claimed = claimed_user_id(params, data)
    if not user_id_matches_init_data(user_id, claimed):
        return 0, "user_id mismatch"
    if is_banned(user_id) and not is_admin(user_id):
        return 0, "Акаунт заблоковано"
    return user_id, None


def _optional_webapp_user(handler, params=None, data=None):
    init_data = _init_data_from_request(handler, data)
    if not init_data:
        claimed = claimed_user_id(params, data)
        if claimed:
            return 0, "missing initData"
        return 0, None
    return _require_webapp_user(handler, params=params, data=data)


def _reject_user_auth(handler, error: str):
    status = 403 if error == "Акаунт заблоковано" else 401
    _json_response(handler, {"ok": False, "error": error or "Unauthorized"}, status)


def _issue_admin_session(user_id: int = 0) -> str:
    token = secrets.token_hex(24)
    _admin_sessions[token] = (int(user_id or 0), time.time() + ADMIN_INITDATA_SESSION_TTL)
    return token


def _admin_session_user_still_admin(cred: str, session) -> bool:
    """Sessions tied to a Telegram user must still belong to a current admin."""
    try:
        s_uid = int(session[0] or 0)
    except (TypeError, ValueError, IndexError):
        s_uid = 0
    if s_uid and not is_admin(s_uid):
        _admin_sessions.pop(cred, None)
        logging.warning(f"[SECURITY] Admin session revoked: user {s_uid} is no longer an admin")
        return False
    return True


def _rl_admin_check(ip: str, password: str) -> tuple:
    cred = str(password or "")
    if not cred:
        logging.warning(f"[SECURITY] Failed admin login from {ip}")
        return False, "Невірний пароль."
    session = _admin_sessions.get(cred)
    if session:
        s_uid, s_exp = session
        if time.time() < s_exp:
            if _admin_session_user_still_admin(cred, session):
                return True, ""
            return False, "Невірний пароль."
        del _admin_sessions[cred]
    logging.warning(f"[SECURITY] Failed admin login from {ip}")
    return False, "Невірний пароль."

def _parse_ip(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    elif text.count(":") == 1 and "." in text:
        text = text.split(":", 1)[0]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _ip_is_private(addr) -> bool:
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast)


def _get_client_ip(handler) -> str:
    """Client IP behind Render's reverse proxy.

    The leftmost X-Forwarded-For entry is client-controlled and spoofable, so
    prefer Cloudflare's header when present, otherwise the rightmost public
    address appended by the trusted proxy chain.
    """
    cf = _parse_ip(handler.headers.get("CF-Connecting-IP", ""))
    if cf is not None:
        return str(cf)
    xff = handler.headers.get("X-Forwarded-For", "") or ""
    parsed = [a for a in (_parse_ip(part) for part in xff.split(",")) if a is not None]
    for addr in reversed(parsed):
        if not _ip_is_private(addr):
            return str(addr)
    if parsed:
        return str(parsed[-1])
    return handler.client_address[0] if handler.client_address else "unknown"


# ── Mini App admin password brute-force protection ──
_rl_admin_global_fails: list = []
_rl_admin_global_lockout = {"until": 0.0}
ADMIN_WEB_MAX_FAILS_PER_IP = 5
ADMIN_WEB_MAX_FAILS_GLOBAL = 10
ADMIN_WEB_FAIL_WINDOW_SEC = 15 * 60
ADMIN_WEB_LOCKOUT_SEC = 15 * 60


def _admin_web_lock_remaining(ip: str) -> int:
    now = time.time()
    with _rl_lock:
        until = max(float(_rl_admin_lockout.get(ip, 0) or 0), float(_rl_admin_global_lockout.get("until", 0) or 0))
    return int(until - now) + 1 if until > now else 0


def _admin_web_record_failure(ip: str) -> bool:
    """Record a failed password attempt. Returns True if a lockout was triggered now."""
    now = time.time()
    triggered = False
    with _rl_lock:
        fails = _rl_admin_fails[ip]
        fails[:] = [t for t in fails if now - t < ADMIN_WEB_FAIL_WINDOW_SEC]
        fails.append(now)
        _rl_admin_global_fails[:] = [t for t in _rl_admin_global_fails if now - t < ADMIN_WEB_FAIL_WINDOW_SEC]
        _rl_admin_global_fails.append(now)
        if len(fails) >= ADMIN_WEB_MAX_FAILS_PER_IP and float(_rl_admin_lockout.get(ip, 0) or 0) <= now:
            _rl_admin_lockout[ip] = now + ADMIN_WEB_LOCKOUT_SEC
            _rl_admin_fails[ip] = []
            triggered = True
        if len(_rl_admin_global_fails) >= ADMIN_WEB_MAX_FAILS_GLOBAL and float(_rl_admin_global_lockout.get("until", 0) or 0) <= now:
            _rl_admin_global_lockout["until"] = now + ADMIN_WEB_LOCKOUT_SEC
            _rl_admin_global_fails[:] = []
            triggered = True
    if triggered:
        logging.warning(f"[SECURITY] Mini App admin password lockout triggered (ip={ip})")
        try:
            _send_tg_message(
                MY_ID,
                "🚨 Безпека: забагато невдалих спроб входу в адмінку Mini App за паролем.\n"
                f"🌐 IP: {ip}\n🔒 Вхід за паролем заблоковано на 15 хвилин.",
            )
        except Exception as exc:
            logging.warning(f"admin lockout alert failed: {exc}")
    return triggered


def _admin_web_reset_failures(ip: str):
    with _rl_lock:
        _rl_admin_fails[ip] = []
        _rl_admin_lockout.pop(ip, None)
        _rl_admin_global_fails[:] = []

_ip_blacklist: dict = {}
_ip_violation_count: dict = collections.defaultdict(int)

def _sec_log(ip: str, path: str, event: str, detail: str = ""):
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        db_exec("INSERT INTO security_log (ts, ip, path, event, detail) VALUES (?,?,?,?,?)",
                (ts, ip[:64], path[:128], event[:64], detail[:256]))
    except Exception:
        pass
    logging.warning(f"[SECURITY] {event} | ip={ip} path={path} | {detail}")

def _ip_is_blocked(ip: str) -> bool:
    until = _ip_blacklist.get(ip, 0)
    return time.time() < until

def _ip_violation(ip: str, path: str, reason: str):
    with _rl_lock:
        _ip_violation_count[ip] += 1
        count = _ip_violation_count[ip]
    _sec_log(ip, path, "VIOLATION", f"#{count} — {reason}")
    if count >= 20:
        with _rl_lock:
            _ip_blacklist[ip] = time.time() + 3600
            _ip_violation_count[ip] = 0
        _sec_log(ip, path, "IP_BLACKLISTED", f"Auto-blacklisted after {count} violations")

_CTRL_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

def _sanitize(text: str, max_len: int = 500) -> str:
    return _CTRL_CHARS_RE.sub("", str(text))[:max_len]

def _valid_player_id(pid: str) -> bool:
    return bool(re.fullmatch(r'\d{5,16}', pid.strip()))

def _rl_cleanup_worker():
    while True:
        time.sleep(600)
        cutoff = time.time() - 3600
        with _rl_lock:
            stale_keys = [k for k, v in _rl_buckets.items() if not v or v[-1] < cutoff]
            for k in stale_keys:
                del _rl_buckets[k]
            stale_ips = [ip for ip, until in _ip_blacklist.items() if time.time() > until]
            for ip in stale_ips:
                del _ip_blacklist[ip]
            stale_fails = [ip for ip, v in _rl_admin_fails.items() if not v]
            for ip in stale_fails:
                del _rl_admin_fails[ip]
            stale_violations = [ip for ip, c in _ip_violation_count.items() if c == 0]
            for ip in stale_violations:
                del _ip_violation_count[ip]

threading.Thread(target=_rl_cleanup_worker, daemon=True).start()

def is_admin_online():
    return (time.time() - admin_last_seen) < 120

POLICY_HTML = ""

MINIAPP_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniapp.html")

def _load_miniapp_html():
    try:
        with open(MINIAPP_HTML_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return "<h1>Mini App не знайдено</h1>"

_ALLOWED_ORIGINS = {"https://web.telegram.org", "https://t.me"}

def _parse_int(value, default=None):
    """Parse ints from JSON/query values without raising into the HTTP handler."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    try:
        text = str(value).strip()
        if not text:
            return default
        return int(text, 10)
    except (TypeError, ValueError):
        return default


_NUMERIC_DM_TARGET_RE = re.compile(r"^\d+$")
_USERNAME_NOT_FOUND_MSG = (
    "❌ Користувача @{name} не знайдено в базі бота. "
    "Вкажи числовий ID або попроси користувача написати боту /start."
)


def _normalize_dm_username(value) -> str:
    text = str(value or "").strip()
    if text.startswith("@"):
        text = text[1:]
    return text.strip().lower()


def _username_sql_norm(column: str) -> str:
    """SQLite and PostgreSQL both support LOWER/TRIM/LTRIM with a character set."""
    return f"LTRIM(LOWER(TRIM(COALESCE({column}, ''))), '@')"


_TABLE_COLUMN_NAMES_CACHE = {}
_TABLE_COLUMN_NAMES_LOCK = threading.Lock()


def _table_column_names(table: str):
    key = str(table or "")
    cached = _TABLE_COLUMN_NAMES_CACHE.get(key)
    if cached is not None:
        return set(cached)
    try:
        if DB_TYPE == "postgres":
            with db_lock:
                _revive_shared_conn_locked(force=False)
        cols = frozenset(str(c).lower() for c in get_table_columns(conn, table))
    except Exception:
        if DB_TYPE == "postgres":
            try:
                with db_lock:
                    _revive_shared_conn_locked(force=True)
                cols = frozenset(str(c).lower() for c in get_table_columns(conn, table))
            except Exception:
                return set()
        else:
            return set()
    with _TABLE_COLUMN_NAMES_LOCK:
        _TABLE_COLUMN_NAMES_CACHE[key] = cols
    return set(cols)


def _custom_discount_bonus_name(pct, min_uc, max_uc):
    pct = int(pct or 0)
    min_uc = int(min_uc or 0)
    max_uc = int(max_uc or 0)
    if min_uc == 0 and max_uc == 0:
        return f"💸 Знижка {pct}% (на будь-який пак)"
    return f"💸 Знижка {pct}% ({min_uc}–{max_uc} UC)"


def _safe_username_lookup(sql, params):
    try:
        return db_query_one(sql, params)
    except Exception as exc:
        logging.warning("username lookup failed (%s): %s", sql, exc)
        return None


def resolve_message_target(target) -> int:
    """Resolve a numeric Telegram ID or @username to a user/chat id.

    Numeric strings matching ^\\d+$ are returned as int immediately.
    Usernames are matched case-insensitively across tables that store them,
    preferring the most recently seen match.
    """
    raw = str(target if target is not None else "").strip()
    if not raw:
        return 0
    numeric_candidate = raw[1:].strip() if raw.startswith("@") else raw
    if _NUMERIC_DM_TARGET_RE.fullmatch(raw) or (
        raw.startswith("@") and _NUMERIC_DM_TARGET_RE.fullmatch(numeric_candidate)
    ):
        try:
            value = int(numeric_candidate)
        except (TypeError, ValueError):
            return 0
        return value if value > 0 else 0
    uname = _normalize_dm_username(raw)
    if not uname:
        return 0

    lookups = []
    profile_cols = _table_column_names("user_profile")
    if "username" in profile_cols:
        lookups.append(
            "SELECT user_id, last_seen FROM user_profile "
            f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
            "ORDER BY last_seen DESC LIMIT 1"
        )
    known_cols = _table_column_names("known_users")
    if "username" in known_cols and "user_id" in known_cols:
        lookups.append(
            "SELECT user_id, updated_at FROM known_users "
            f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT 1"
        )
    lookups.extend((
        "SELECT chat_id, created_at FROM orders "
        f"WHERE {_username_sql_norm('user')}=? AND chat_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
        "SELECT user_id, created_at FROM tickets "
        f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
        "SELECT user_id, created_at FROM pending_wheel_spins "
        f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
        "SELECT user_id, created_at FROM donations "
        f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
        "SELECT user_id, created_at FROM refund_requests "
        f"WHERE {_username_sql_norm('username')}=? AND user_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
    ))
    review_cols = _table_column_names("reviews")
    if "user_id" in review_cols and "user" in review_cols:
        order_col = "id" if "id" in review_cols else "rowid"
        lookups.append(
            f"SELECT user_id, {order_col} FROM reviews "
            f"WHERE {_username_sql_norm('user')}=? AND user_id IS NOT NULL "
            f"ORDER BY {order_col} DESC LIMIT 1"
        )

    candidates = []
    for sql in lookups:
        row = _safe_username_lookup(sql, (uname,))
        if not row:
            continue
        found = _parse_int(row[0], 0) or 0
        if found <= 0:
            continue
        stamp = str(row[1] or "") if len(row) > 1 else ""
        candidates.append((stamp, found))
    if not candidates:
        return 0
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def username_not_found_error(target) -> str:
    name = _normalize_dm_username(target) or str(target or "").strip().lstrip("@")
    return _USERNAME_NOT_FOUND_MSG.format(name=name or "user")


def _admin_lookup_user_id(query_raw: str) -> int:
    """Resolve a Telegram ID or @username from every table that stores either."""
    return resolve_message_target(query_raw)


def _admin_username_for_user(user_id: int):
    lookups = []
    if "username" in _table_column_names("known_users"):
        lookups.append(
            "SELECT username FROM known_users WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1"
        )
    if "username" in _table_column_names("user_profile"):
        lookups.append(
            "SELECT username FROM user_profile WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1"
        )
    lookups.extend((
        "SELECT user FROM orders WHERE chat_id=? AND user IS NOT NULL AND user!='' LIMIT 1",
        "SELECT username FROM tickets WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
        "SELECT username FROM pending_wheel_spins WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
        "SELECT username FROM donations WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
    ))
    for sql in lookups:
        try:
            row = db_query_one(sql, (user_id,))
        except Exception:
            continue
        if row and row[0]:
            return str(row[0]).lstrip("@")
    return None


_reviews_id_col_cache = None
_reviews_id_col_lock = threading.Lock()


def _reviews_id_column() -> str:
    global _reviews_id_col_cache
    if _reviews_id_col_cache:
        return _reviews_id_col_cache
    with _reviews_id_col_lock:
        if _reviews_id_col_cache:
            return _reviews_id_col_cache
        result = "rowid"
        try:
            cols = [str(c).lower() for c in get_table_columns(conn, "reviews")]
            if "id" in cols:
                result = "id"
        except Exception:
            result = "rowid"
        _reviews_id_col_cache = result
        return result


def _cors_origin(handler) -> str:
    origin = handler.headers.get("Origin", "")
    if not origin or origin == "null":
        return "null"
    allowed = set(_ALLOWED_ORIGINS)
    own = _get_domain()
    if own:
        allowed.add(f"https://{own}")
        allowed.add(f"http://{own}")
    webapp_url = os.environ.get("WEBAPP_URL", "").strip()
    if webapp_url:
        try:
            parsed = urllib.parse.urlparse(webapp_url)
            if parsed.scheme and parsed.netloc:
                allowed.add(f"{parsed.scheme}://{parsed.netloc}")
        except Exception:
            pass
    host = (handler.headers.get("Host") or "").strip()
    if host:
        allowed.add(f"https://{host}")
        allowed.add(f"http://{host}")
        host_name = host.split(":")[0]
        if host_name and host_name != host:
            allowed.add(f"https://{host_name}")
            allowed.add(f"http://{host_name}")
    if origin in allowed:
        return origin
    return "null"

def _request_lang(handler):
    try:
        header = (handler.headers.get("X-App-Lang") or "").strip()
    except Exception:
        header = ""
    if i18n.is_supported_lang(header):
        return header
    try:
        path = handler.path or ""
        query = path.split("?", 1)[1] if "?" in path else ""
        params = dict(urllib.parse.parse_qsl(query))
        requested = (params.get("lang") or "").strip()
        if i18n.is_supported_lang(requested):
            return requested
    except Exception:
        pass
    try:
        user_id, _err = _optional_webapp_user(handler, params=None)
        if user_id:
            return i18n.get_user_lang(user_id)
    except Exception:
        pass
    return "uk"


def _json_response(handler, data, status=200):
    try:
        path = (handler.path or "").split("?")[0]
        if path.startswith("/api/") and not path.startswith("/api/admin"):
            data = i18n.localize_payload(data, _request_lang(handler))
    except Exception as loc_exc:
        logging.warning("response localization failed: %s", loc_exc)
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", _cors_origin(handler))
    handler.send_header("Vary", "Origin")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)

def _html_response(handler, html):
    body = html.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
    handler.send_header("Pragma", "no-cache")
    handler.send_header("Expires", "0")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
    handler.send_header("Content-Security-Policy",
        "default-src 'self' https://telegram.org https://*.telegram.org; "
        "script-src 'self' 'unsafe-inline' https://telegram.org https://*.telegram.org; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: https:; connect-src 'self' https:; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org https://telegram.org")
    handler.end_headers()
    handler.wfile.write(body)

def _send_tg_message(chat_id, text, parse_mode=None, reply_markup=None):
    try:
        payload = {"chat_id": chat_id, "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False) if not isinstance(reply_markup, str) else reply_markup
        params = urllib.parse.urlencode(payload).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=params)
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", "replace")
        parsed = json.loads(raw) if raw else {}
        return bool(parsed.get("ok"))
    except Exception as e:
        logging.warning(f"_send_tg_message failed: {e}")
        return False


def _send_tg_message_async(chat_id, text, parse_mode=None):
    threading.Thread(
        target=_send_tg_message,
        args=(chat_id, text, parse_mode),
        daemon=True,
    ).start()

def push_notification(user_id, ntype, message):
    try:
        db_exec("INSERT INTO notifications (user_id, type, message, created_at) VALUES (?,?,?,?)",
                (user_id, ntype, message, created_at_now()))
    except Exception as e:
        logging.warning(f"push_notification error: {e}")

def _normalize_bank_name(name):
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def _parse_order_amount_uah(value):
    """Parse orders.amount (TEXT like "100", "100.50", "100,5", "100 грн") to float UAH, or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None
    text = str(value).replace("\u00a0", " ").strip().lower()
    if not text:
        return None
    text = text.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", text.replace(" ", ""))
    if not m:
        return None
    try:
        num = float(m.group(0))
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _order_is_monobank_payable(payment_card_id, payment_bank, payment_method=None):
    """Same rule as /api/verify-payment: only Monobank (or legacy unset) orders are auto-checked."""
    card_id = str(payment_card_id or "").strip()
    bank = str(payment_bank or "").strip()
    method = str(payment_method or "").strip().lower()
    if (card_id and card_id != "monobank") or (bank and not _is_monobank_name(bank)):
        return False
    if method.startswith("crypto_") or method in ("referral", "stars", "bonus", "gift"):
        return False
    return True


def _select_monobank_webhook_candidates(rows, webhook_amount_uah):
    """Pick pending Monobank orders whose OWN stored amount matches the webhook amount.

    Exact matches (|diff| < 0.01) win over the ±1 UAH fallback; within a group the
    original row order (oldest first) is kept. Returns [(id, pack, player_id, chat_id, order_amount_uah)].
    """
    exact, near = [], []
    for row in rows or []:
        oid, pack, player_id, chat_id = row[0], row[1], row[2], row[3]
        card_id = row[5] if len(row) > 5 else None
        bank = row[6] if len(row) > 6 else None
        method = row[7] if len(row) > 7 else None
        payment = row[9] if len(row) > 9 else None
        if _order_blocks_monobank_auto(card_id, bank, method, payment):
            continue
        order_amount = _parse_order_amount_uah(row[4] if len(row) > 4 else None)
        if order_amount is None or order_amount <= 0:
            continue
        diff = abs(order_amount - webhook_amount_uah)
        item = (oid, pack, player_id, chat_id, order_amount, row[8] if len(row) > 8 else None)
        if diff < 0.01:
            exact.append(item)
        elif diff <= 1.0 + 1e-9:
            near.append(item)
    return exact if exact else near


def _order_blocks_monobank_auto(payment_card_id, payment_bank, payment_method=None, payment=None):
    """True when an order must never be auto-confirmed through Monobank."""
    if str(payment or "").strip().lower() == "bonus":
        return True
    return not _order_is_monobank_payable(payment_card_id, payment_bank, payment_method)


def _monobank_webhook_decision(candidates):
    """Decide what the Monobank webhook does with amount-matching pending orders.

    candidates: [(id, pack, player_id, chat_id, amount, created_at)] (created_at optional).
    Returns ("none", []), ("deliver", [candidate]) or ("ambiguous", competing_candidates).
    Every open pending order matching the amount competes, regardless of its age:
    an order stops competing only when it is paid, cancelled or otherwise no longer pending.
    """
    cands = list(candidates or [])
    if not cands:
        return "none", []
    if len(cands) == 1:
        return "deliver", [cands[0]]
    return "ambiguous", cands


def _monobank_amount_competitors(order_id, order_amount_uah, owner_chat_id):
    """Other users' active pending Monobank orders whose amount is within ±1 UAH.

    Used by /api/verify-payment and the paid_ callback: if another user is waiting
    for a transfer of the same amount, the payment cannot be attributed safely.
    """
    if order_amount_uah is None or order_amount_uah <= 0:
        return []
    try:
        rows = db_query(
            "SELECT id, chat_id, amount, payment_card_id, payment_bank, payment_method, payment, created_at "
            "FROM orders WHERE status='pending' AND id<>?",
            (order_id,),
        )
    except Exception as e:
        logging.error(f"Monobank competitor lookup failed: {e}")
        return [("lookup_failed", None)]
    try:
        owner = int(owner_chat_id or 0)
    except (TypeError, ValueError):
        owner = 0
    out = []
    for row in rows or []:
        oid, chat_id, amount, card_id, bank, method, payment = row[:7]
        try:
            other = int(chat_id or 0)
        except (TypeError, ValueError):
            other = 0
        if owner and other == owner:
            continue
        if _order_blocks_monobank_auto(card_id, bank, method, payment):
            continue
        other_amount = _parse_order_amount_uah(amount)
        if other_amount is None or other_amount <= 0:
            continue
        if abs(other_amount - order_amount_uah) > 1.0 + 1e-9:
            continue
        out.append((oid, chat_id))
    return out


def _notify_admin_monobank_ambiguous(amount_uah, order_ids, source, checked_order_id=None):
    ids = ", ".join(str(x) for x in order_ids)
    head = f"⚠️ MONOBANK: неоднозначна оплата ({source})\n"
    body = (
        f"💵 Сума: {float(amount_uah):.2f} грн\n"
        f"🆔 Конкуруючі замовлення: {ids}\n"
    )
    if checked_order_id:
        body += f"🔎 Перевірку запустив: {checked_order_id}\n"
    body += "Кілька неоплачених замовлень на однакову суму. Авто-видачу зупинено — перевірте оплату вручну."
    try:
        _send_tg_message(MY_ID, head + body)
    except Exception as e:
        logging.warning(f"ambiguous monobank admin notify failed: {e}")


def _is_monobank_name(name):
    n = _normalize_bank_name(name)
    if not n:
        return True
    if n in _MONOBANK_ALIASES:
        return True
    return "mono" in n or "моно" in n


def _card_public_dict(card_id, bank_name, card_number, holder_name="", note="", is_monobank=False):
    return {
        "id": card_id,
        "bank_name": bank_name or ("Monobank" if is_monobank else "Картка"),
        "card_number": card_number or "",
        "holder_name": holder_name or "",
        "note": note or "",
        "is_monobank": bool(is_monobank),
        "requires_receipt": not bool(is_monobank),
    }


def _payment_card_rows(active_only=False):
    sql = "SELECT id, bank_name, card_number, is_active, added_at, holder_name, note FROM payment_cards"
    if active_only:
        sql += " WHERE is_active=1"
    sql += " ORDER BY id"
    try:
        return db_query(sql)
    except Exception:
        fallback = "SELECT id, bank_name, card_number, is_active, added_at FROM payment_cards"
        if active_only:
            fallback += " WHERE is_active=1"
        fallback += " ORDER BY id"
        rows = db_query(fallback)
        return [tuple(list(r) + ["", ""]) for r in rows]


def _monobank_checkout_card():
    for row in _payment_card_rows(active_only=True):
        bank_name, card_number = row[1], row[2]
        if _is_monobank_name(bank_name) or str(card_number or "") == str(PAYMENT_CARD):
            return _card_public_dict(
                "monobank",
                bank_name or "Monobank",
                card_number or PAYMENT_CARD,
                holder_name=row[5] if len(row) > 5 else "",
                note=row[6] if len(row) > 6 else "",
                is_monobank=True,
            )
    return _card_public_dict("monobank", "Monobank", PAYMENT_CARD, is_monobank=True)


def _extra_checkout_cards():
    cards = []
    for row in _payment_card_rows(active_only=True):
        bank_name, card_number = row[1], row[2]
        if _is_monobank_name(bank_name) or str(card_number or "") == str(PAYMENT_CARD):
            continue
        cards.append(_card_public_dict(
            row[0],
            bank_name,
            card_number,
            holder_name=row[5] if len(row) > 5 else "",
            note=row[6] if len(row) > 6 else "",
            is_monobank=False,
        ))
    return cards


def _public_checkout_cards():
    return [_monobank_checkout_card()] + _extra_checkout_cards()


def _detect_image_mime(data):
    if not data:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _validate_receipt_url(url):
    raw = str(url or "").strip()
    if not raw:
        return "", None
    if len(raw) > RECEIPT_URL_MAX:
        return "", "Посилання на квитанцію задовге"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "", "Посилання на квитанцію має починатися з http:// або https://"
    return raw, None


def _decode_receipt_image_bytes(data, declared_mime=""):
    if not data:
        return None, None, "Порожній файл квитанції"
    if len(data) > MAX_RECEIPT_IMAGE_BYTES:
        return None, None, "Скріншот завеликий. Максимум 2 МБ"
    mime = _detect_image_mime(data)
    if not mime:
        return None, None, "Можна завантажити лише зображення (JPG, PNG, WEBP або GIF)"
    declared = str(declared_mime or "").split(";")[0].strip().lower()
    if declared and declared not in ("image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "application/octet-stream"):
        return None, None, "Можна завантажити лише зображення (JPG, PNG, WEBP або GIF)"
    return data, mime, None


def _decode_receipt_image_payload(payload, declared_mime=""):
    raw = str(payload or "").strip()
    if not raw:
        return None, None, None
    if "," in raw and raw.lower().startswith("data:"):
        header, raw = raw.split(",", 1)
        if not declared_mime and ";" in header:
            declared_mime = header[5:].split(";")[0]
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception:
        return None, None, "Невірний формат скріншота"
    return _decode_receipt_image_bytes(data, declared_mime)


def _prune_old_receipts():
    try:
        cutoff = (datetime.now() - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
        db_exec("DELETE FROM order_receipts WHERE created_at < ?", (cutoff,))
    except Exception as exc:
        logging.warning(f"order_receipts prune failed: {exc}")


def _store_receipt(user_id, image_bytes, mime):
    receipt_id = uuid.uuid4().hex[:16]
    db_exec(
        "INSERT INTO order_receipts (id, user_id, mime, image_b64, created_at) VALUES (?,?,?,?,?)",
        (receipt_id, user_id, mime, base64.b64encode(image_bytes).decode("ascii"), created_at_now()),
    )
    _prune_old_receipts()
    return receipt_id


def _load_receipt_admin(receipt_id):
    row = db_query_one("SELECT mime, image_b64 FROM order_receipts WHERE id=?", (receipt_id,))
    if not row or not row[1]:
        return None, None
    mime = row[0] or "image/jpeg"
    return mime, row[1]


def _load_receipt_for_user(receipt_id, user_id):
    row = db_query_one("SELECT user_id, mime, image_b64 FROM order_receipts WHERE id=?", (receipt_id,))
    if not row:
        return None, None, "Квитанцію не знайдено. Завантажте скріншот ще раз."
    try:
        owner = int(row[0] or 0)
    except (TypeError, ValueError):
        owner = 0
    if owner != int(user_id):
        return None, None, "Квитанцію не знайдено. Завантажте скріншот ще раз."
    try:
        image_bytes = base64.b64decode(row[2] or "")
    except Exception:
        return None, None, "Невірний формат скріншота"
    mime = row[1] or _detect_image_mime(image_bytes) or "image/jpeg"
    return image_bytes, mime, None


def _find_checkout_card(payment_card_id="", payment_bank=""):
    cards = _public_checkout_cards()
    card_id = str(payment_card_id or "").strip()
    bank = str(payment_bank or "").strip()
    if card_id:
        if card_id.lower() in ("monobank", "mono", "0"):
            return cards[0], None
        for card in cards:
            if str(card["id"]) == card_id:
                return card, None
        return None, "Картку не знайдено або її вимкнено"
    if not bank or _is_monobank_name(bank):
        return cards[0], None
    wanted = _normalize_bank_name(bank)
    for card in cards:
        if not card["is_monobank"] and _normalize_bank_name(card["bank_name"]) == wanted:
            return card, None
    return None, "Картку не знайдено або її вимкнено"


def _store_order_amount(value):
    try:
        amount = round(float(value or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    if abs(amount - round(amount)) < 1e-9:
        return str(int(round(amount)))
    return f"{amount:.2f}"


def _referral_covered_payment():
    return {
        "payment_bank": "Реферальний баланс",
        "payment_card_id": "referral",
        "payment_card_label": "Реферальний баланс",
        "receipt_url": "",
        "receipt_id": "",
        "requires_receipt": False,
        "is_monobank": False,
        "image_bytes": None,
        "image_mime": None,
        "holder_name": "",
        "note": "",
        "payment_method": "referral",
        "crypto_currency": "",
        "crypto_amount": "",
        "crypto_rate_uah": "",
        "crypto_wallet_address": "",
        "crypto_tx_hash": "",
        "crypto_memo": "",
    }


def _checkout_wants_referral(data):
    if not isinstance(data, dict):
        return False, None
    use = bool(data.get("use_referral_balance"))
    requested = data.get("referral_uah")
    try:
        requested_val = float(requested) if requested not in (None, "") else None
    except (TypeError, ValueError):
        requested_val = None
    if requested_val and requested_val > 0:
        use = True
    return use, requested_val


def _apply_referral_checkout(user_id, order_id, payable, data):
    use, requested = _checkout_wants_referral(data)
    quote = growth_features.quote_referral_checkout(user_id, payable, use_balance=use, requested_uah=requested)
    if use and not quote.get("ok"):
        return None, quote.get("error") or "Реферальний баланс недостатній або вже використано"
    applied = float(quote.get("applied_uah") or 0)
    remaining = float(quote.get("payable_uah") or payable or 0)
    if use and applied <= 0:
        return None, "Реферальний баланс недостатній або вже використано"
    if applied > 0:
        hold = growth_features.hold_referral_for_order(user_id, order_id, applied)
        if not hold.get("ok"):
            return None, hold.get("error") or "Не вдалося списати реферальний баланс"
        applied = float(hold.get("applied_uah") or applied)
        remaining = round(max(0.0, float(payable or 0) - applied), 2)
    return {
        "applied_uah": round(applied, 2),
        "payable_uah": remaining,
        "original_uah": round(float(payable or 0), 2),
        "fully_covered": remaining <= 0 and applied > 0,
    }, None


def _gift_covered_payment():
    return {
        "payment_bank": "Подарунковий баланс",
        "payment_card_id": "gift",
        "payment_card_label": "Подарунковий баланс",
        "receipt_url": "",
        "receipt_id": "",
        "requires_receipt": False,
        "is_monobank": False,
        "image_bytes": None,
        "image_mime": None,
        "holder_name": "",
        "note": "",
        "payment_method": "gift",
        "crypto_currency": "",
        "crypto_amount": "",
        "crypto_rate_uah": "",
        "crypto_wallet_address": "",
        "crypto_tx_hash": "",
        "crypto_memo": "",
    }


def _checkout_wants_gift(data):
    if not isinstance(data, dict):
        return False, None
    use = bool(data.get("use_gift_balance"))
    requested = data.get("gift_uah")
    try:
        requested_val = float(requested) if requested not in (None, "") else None
    except (TypeError, ValueError):
        requested_val = None
    if requested_val is not None and requested_val < 0:
        return True, requested_val
    if requested_val and requested_val > 0:
        use = True
    return use, requested_val


def _apply_gift_checkout(user_id, order_id, payable, data, pack=None):
    if gift_certificates.is_gift_cert_pack(pack):
        use, _requested = _checkout_wants_gift(data)
        if use:
            return None, "Подарунковим балансом не можна купити сертифікат"
        return {
            "applied_uah": 0.0,
            "payable_uah": round(float(payable or 0), 2),
            "original_uah": round(float(payable or 0), 2),
            "fully_covered": False,
        }, None
    use, requested = _checkout_wants_gift(data)
    if requested is not None and requested < 0:
        return None, "Невірна сума подарункового балансу"
    quote = gift_certificates.quote_checkout(user_id, payable, use_balance=use, requested_uah=requested)
    if use and not quote.get("ok"):
        return None, quote.get("error") or "Подарунковий баланс недостатній або вже використано"
    applied = float(quote.get("applied_uah") or 0)
    remaining = float(quote.get("payable_uah") or payable or 0)
    if use and applied <= 0:
        return None, "Подарунковий баланс недостатній або вже використано"
    if applied > 0:
        hold = gift_certificates.hold_for_order(user_id, order_id, applied)
        if not hold.get("ok"):
            return None, hold.get("error") or "Не вдалося списати подарунковий баланс"
        applied = float(hold.get("applied_uah") or applied)
        remaining = round(max(0.0, float(payable or 0) - applied), 2)
    return {
        "applied_uah": round(applied, 2),
        "payable_uah": remaining,
        "original_uah": round(float(payable or 0), 2),
        "fully_covered": remaining <= 0 and applied > 0,
    }, None


def _refund_gift_hold(order_id):
    try:
        gift_certificates.refund_for_order(order_id)
    except Exception as exc:
        logging.warning("gift refund failed for %s: %s", order_id, exc)


def _persist_gift_paid(order_id, gift_pay, pay_info=None):
    try:
        db_exec(
            "UPDATE orders SET gift_paid_uah=? WHERE id=?",
            (float((gift_pay or {}).get("applied_uah") or 0), order_id),
        )
    except Exception as exc:
        logging.warning("failed to persist gift_paid_uah: %s", exc)
    if pay_info and str(pay_info.get("payment_method") or "") == "gift":
        try:
            db_exec(
                "UPDATE orders SET payment_method=?, payment_verified=1 WHERE id=?",
                ("gift", order_id),
            )
        except Exception as exc:
            logging.warning("failed to persist gift payment method: %s", exc)


def _on_order_payment_confirmed(order_id):
    try:
        gift_certificates.on_payment_confirmed(order_id)
    except Exception as exc:
        logging.warning("gift cert issue after payment failed for %s: %s", order_id, exc)


def _resolve_gift_crypto_payment(data, payable_uah):
    currency = _crypto_method_code(data)
    if not currency:
        return None, "Оберіть спосіб криптооплати"
    wallet_row = None
    for row in _crypto_wallet_rows():
        if str(row[0] or "").upper() == currency:
            wallet_row = row
            break
    if not wallet_row:
        return None, "Криптогаманець не налаштовано"
    address = str(wallet_row[1] or "").strip()
    enabled = bool(wallet_row[3])
    memo = str(wallet_row[2] or "").strip()
    if not enabled or not address:
        return None, "Цей криптогаманець вимкнено"
    quote = crypto_rates.quote_crypto_from_uah(payable_uah, currency)
    if not quote.get("ok"):
        return None, quote.get("error") or crypto_rates.UNAVAILABLE_BOTH
    try:
        amount = float(quote.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if not math.isfinite(amount) or amount <= 0:
        return None, "Невірна сума криптооплати"
    method = "crypto_gram" if currency == "GRAM" else "crypto_usdt_ton"
    label = _format_crypto_admin_line(currency, quote.get("amount_display"), quote.get("rate_uah"), payable_uah)
    return {
        "payment_bank": label,
        "payment_card_id": method,
        "payment_card_label": label,
        "receipt_url": "",
        "receipt_id": "",
        "requires_receipt": False,
        "is_monobank": False,
        "image_bytes": None,
        "image_mime": None,
        "holder_name": "",
        "note": memo,
        "payment_method": method,
        "crypto_currency": currency,
        "crypto_amount": quote.get("amount_display") or "",
        "crypto_rate_uah": "" if quote.get("rate_uah") is None else f"{float(quote['rate_uah']):.6f}".rstrip("0").rstrip("."),
        "crypto_wallet_address": address,
        "crypto_tx_hash": "",
        "crypto_memo": memo,
        "crypto_quote": quote,
    }, None


def _create_gift_cert_order(user_id, username, data):
    """Create a pending gift-certificate order using the existing payment resolvers."""
    if not isinstance(data, dict):
        return None, "Невірні дані"
    if data.get("use_gift_balance") or data.get("gift_uah"):
        return None, "Подарунковим балансом не можна купити сертифікат"
    amount = gift_certificates.normalize_amount(data.get("amount_uah") or data.get("amount"))
    if not amount:
        return None, "Оберіть сертифікат на 100, 200 або 500 грн"
    pack = gift_certificates.pack_name(amount)
    order_id = str(uuid.uuid4()).replace("-", "")[:12].upper()
    method_raw = str(data.get("payment_method") or "card").strip().lower()
    if method_raw in ("stars", "xtr"):
        return None, "Сертифікати не можна оплатити зірками. Оберіть картку або крипту."
    if False:
        pay_info = {
            "payment_bank": "Telegram Stars",
            "payment_card_id": "stars",
            "payment_card_label": "Telegram Stars",
            "receipt_url": "",
            "receipt_id": "",
            "requires_receipt": False,
            "is_monobank": False,
            "payment_method": "stars",
            "crypto_currency": "",
            "crypto_amount": str(gift_certificates.stars_for_uah(amount, get_effective_stars_rate())),
            "crypto_rate_uah": "",
            "crypto_wallet_address": "",
            "crypto_tx_hash": "",
            "crypto_memo": "",
        }
    elif _crypto_method_code(data) or method_raw.startswith("crypto") or method_raw in ("gram", "usdt", "usdt_ton"):
        pay_info, pay_err = _resolve_gift_crypto_payment(data, amount)
        if pay_err:
            return None, pay_err
        pay_info["crypto_memo"] = order_id
    else:
        pay_info, pay_err = _resolve_order_payment(data, user_id)
        if pay_err:
            return None, pay_err
    db_exec(
        "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_bank, payment_card_id, payment_card_label, receipt_url, receipt_id, original_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id,
            username or str(user_id),
            pack,
            "pending",
            user_id,
            str(user_id),
            created_at_now(),
            _store_order_amount(amount),
            pay_info.get("payment_bank") or None,
            pay_info.get("payment_card_id") or None,
            pay_info.get("payment_card_label") or None,
            pay_info.get("receipt_url") or None,
            pay_info.get("receipt_id") or None,
            amount,
        ),
    )
    _persist_order_crypto_fields(order_id, pay_info)
    try:
        db_exec("UPDATE orders SET payment_method=? WHERE id=?", (pay_info.get("payment_method") or "card", order_id))
    except Exception:
        pass
    stars = gift_certificates.stars_for_uah(amount, get_effective_stars_rate())
    return {
        "ok": True,
        "order_id": order_id,
        "pack": pack,
        "amount_uah": amount,
        "stars": stars,
        "payment_method": pay_info.get("payment_method") or "card",
        "payment_bank": pay_info.get("payment_bank") or "",
        "crypto_payment": ({
            "currency": pay_info.get("crypto_currency") or "",
            "amount": pay_info.get("crypto_amount") or "",
            "wallet_address": pay_info.get("crypto_wallet_address") or "",
            "memo": pay_info.get("crypto_memo") or "",
            "payment_method": pay_info.get("payment_method") or "",
        } if str(pay_info.get("payment_method") or "").startswith("crypto_") else None),
    }, None


def _gift_stars_invoice_link(user_id, order_id, amount_uah, stars):
    payload = f"gift_cert_{order_id}_{int(user_id)}"
    title = f"Сертифікат {int(amount_uah)} грн"
    body = {
        "title": title,
        "description": f"Подарунковий сертифікат Nezuko на {int(amount_uah)} грн",
        "payload": payload,
        "provider_token": "",
        "currency": "XTR",
        "prices": [{"label": title, "amount": int(stars)}],
    }
    try:
        resp = _tg_api_request("createInvoiceLink", fields={
            "title": body["title"],
            "description": body["description"],
            "payload": body["payload"],
            "provider_token": "",
            "currency": "XTR",
            "prices": json.dumps(body["prices"]),
        })
        raw = resp.read() if hasattr(resp, "read") else resp
        result = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        if isinstance(result, dict) and result.get("ok") and result.get("result"):
            return str(result.get("result")), payload
    except Exception as exc:
        logging.warning("gift cert invoice link failed: %s", exc)
    return "", payload


def _resolve_order_payment(data, user_id):
    selected, card_err = _find_checkout_card(
        data.get("payment_card_id"),
        data.get("payment_bank"),
    )
    if card_err:
        # Monobank / omitted bank must keep working even if extra-card lookup fails.
        bank = str(data.get("payment_bank") or "").strip()
        card_id = str(data.get("payment_card_id") or "").strip()
        if not card_id and (not bank or _is_monobank_name(bank)):
            selected = _monobank_checkout_card()
        else:
            return None, card_err

    receipt_url = ""
    image_bytes = None
    image_mime = None
    receipt_id = str(data.get("receipt_id") or "").strip()

    if selected.get("requires_receipt"):
        receipt_url, url_err = _validate_receipt_url(data.get("receipt_url"))
        if url_err:
            return None, url_err
        if receipt_id:
            image_bytes, image_mime, rec_err = _load_receipt_for_user(receipt_id, user_id)
            if rec_err:
                return None, rec_err
        elif data.get("receipt_image"):
            image_bytes, image_mime, rec_err = _decode_receipt_image_payload(
                data.get("receipt_image"),
                data.get("receipt_mime") or "",
            )
            if rec_err:
                return None, rec_err
            if image_bytes:
                receipt_id = _store_receipt(user_id, image_bytes, image_mime)
        if not receipt_url and not image_bytes:
            return None, "Для цієї картки додайте скріншот квитанції або посилання на чек"
    else:
        receipt_id = ""

    return {
        "payment_bank": selected.get("bank_name") or "",
        "payment_card_id": str(selected.get("id") or "monobank"),
        "payment_card_label": selected.get("bank_name") or "",
        "receipt_url": receipt_url,
        "receipt_id": receipt_id,
        "requires_receipt": bool(selected.get("requires_receipt")),
        "is_monobank": bool(selected.get("is_monobank")),
        "image_bytes": image_bytes,
        "image_mime": image_mime,
        "holder_name": selected.get("holder_name") or "",
        "note": selected.get("note") or "",
        "payment_method": "card",
        "crypto_currency": "",
        "crypto_amount": "",
        "crypto_rate_uah": "",
        "crypto_wallet_address": "",
        "crypto_tx_hash": "",
        "crypto_memo": "",
    }, None


CRYPTO_WALLET_CODES = ("GRAM", "USDT_TON")
_CRYPTO_ADDR_RE = re.compile(r"^[A-Za-z0-9_\-:+/=]{20,128}$")
_CRYPTO_METHOD_MAP = {
    "crypto_gram": "GRAM",
    "gram": "GRAM",
    "crypto_usdt_ton": "USDT_TON",
    "usdt_ton": "USDT_TON",
    "usdt": "USDT_TON",
}


def _ensure_crypto_wallet_rows():
    now = created_at_now()
    for code in CRYPTO_WALLET_CODES:
        try:
            db_exec(
                "INSERT OR IGNORE INTO crypto_wallets (code, address, memo, enabled, updated_at) VALUES (?,?,?,?,?)",
                (code, "", "", 0, now),
            )
        except Exception as exc:
            logging.warning("crypto wallet seed failed for %s: %s", code, exc)


def _crypto_wallet_rows():
    _ensure_crypto_wallet_rows()
    try:
        return db_query("SELECT code, address, memo, enabled, updated_at FROM crypto_wallets ORDER BY code")
    except Exception:
        return []


def _ton_crc16(data):
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _validate_crypto_address(address):
    raw = str(address or "").strip()
    if not raw:
        return "", None
    if raw.upper().startswith("T") and not raw.upper().startswith(("EQ", "UQ")):
        return "", "Потрібна адреса гаманця TON, а не TRON/TRC20"
    raw_match = re.fullmatch(r"(-?[01]):([0-9a-fA-F]{64})", raw)
    if raw_match:
        return f"{raw_match.group(1)}:{raw_match.group(2).lower()}", None
    if len(raw) != 48 or raw[:2] not in ("EQ", "UQ", "kQ", "0Q"):
        return "", "Адреса має бути TON-гаманцем: 48 символів EQ/UQ або формат 0:hex"
    padded = raw.replace("-", "+").replace("_", "/")
    try:
        decoded = base64.b64decode(padded + "==", validate=False)
    except Exception:
        return "", "Невірна адреса TON-гаманця"
    if len(decoded) != 36:
        return "", "Невірна адреса TON-гаманця"
    payload, checksum = decoded[:34], decoded[34:]
    expected = _ton_crc16(payload)
    got = (checksum[0] << 8) | checksum[1]
    if got != expected:
        return "", "Невірна контрольна сума адреси TON"
    return raw, None


def _wallet_public_dict(row, rates=None, include_disabled=False):
    code = str(row[0] or "").strip().upper()
    address = str(row[1] or "").strip()
    memo = str(row[2] or "").strip()
    enabled = bool(row[3])
    if not include_disabled and (not enabled or not address):
        return None
    rates = rates or {}
    if code == "GRAM":
        rate_info = rates.get("gram_uah") or {}
        label = "GRAM (TON)"
        method = "crypto_gram"
        unavailable = crypto_rates.UNAVAILABLE_GRAM
    else:
        rate_info = rates.get("usdt_uah") or {}
        label = "USDT (TON)"
        method = "crypto_usdt_ton"
        unavailable = crypto_rates.UNAVAILABLE_USDT
    available = bool(enabled and address and rate_info.get("available"))
    return {
        "code": code,
        "label": label,
        "payment_method": method,
        "address": address,
        "memo": memo,
        "enabled": enabled,
        "network": "TON",
        "available": available,
        "rate_uah": rate_info.get("rate") if rate_info.get("available") else None,
        "rate_updated_at": rate_info.get("updated_at_iso") or "",
        "unavailable_message": "" if available else unavailable,
        "updated_at": (row[4] or "")[:19] if len(row) > 4 else "",
    }


def _admin_crypto_wallets_payload():
    rates = crypto_rates.get_rates()
    wallets = []
    for row in _crypto_wallet_rows():
        item = _wallet_public_dict(row, rates=rates, include_disabled=True)
        if item:
            wallets.append(item)
    return wallets


def _public_crypto_wallets(rates=None):
    rates = rates or crypto_rates.get_rates()
    wallets = []
    for row in _crypto_wallet_rows():
        item = _wallet_public_dict(row, rates=rates, include_disabled=False)
        if item:
            wallets.append(item)
    return wallets


def _tg_payment_options_payload():
    rates = crypto_rates.get_rates()
    wallets = _public_crypto_wallets(rates)
    crypto_available = any(w.get("available") for w in wallets)
    fragment = fragment_prices.public_fragment_payload()
    return {
        "ok": True,
        "cards": _public_checkout_cards(),
        "crypto_wallets": wallets,
        "crypto_available": crypto_available,
        "rates": {
            "usdt_uah": (rates.get("usdt_uah") or {}).get("rate"),
            "gram_uah": (rates.get("gram_uah") or {}).get("rate"),
            "gram_usd": (rates.get("gram_usd") or {}).get("rate"),
            "usdt_available": bool(rates.get("usdt_available")),
            "gram_available": bool(rates.get("gram_available")),
            "updated_at": (rates.get("usdt_uah") or {}).get("updated_at_iso")
            or (rates.get("gram_uah") or {}).get("updated_at_iso")
            or "",
        },
        "fragment": fragment,
        "fragment_auto_price_enabled": fragment_auto_price_enabled(),
        "fragment_markup_pct": fragment_markup_pct(),
        "unavailable_message": "" if crypto_available or not wallets else crypto_rates.UNAVAILABLE_BOTH,
    }


def _crypto_method_code(data):
    raw = str((data or {}).get("payment_method") or "").strip().lower()
    if raw in _CRYPTO_METHOD_MAP:
        return _CRYPTO_METHOD_MAP[raw]
    currency = str((data or {}).get("crypto_currency") or "").strip().upper()
    if currency in CRYPTO_WALLET_CODES:
        return currency
    return ""


def _format_crypto_admin_line(currency, amount, rate_uah, uah_amount):
    currency = str(currency or "").upper()
    label = "GRAM (TON)" if currency == "GRAM" else "USDT (TON)"
    unit = "GRAM" if currency == "GRAM" else "USDT"
    try:
        rate_txt = f"{float(rate_uah):.2f}"
    except (TypeError, ValueError):
        rate_txt = str(rate_uah or "?")
    try:
        uah_txt = f"{float(uah_amount):.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        uah_txt = str(uah_amount or "?")
    return f"💎 {label}: {amount} {unit} (курс {rate_txt} грн, екв. {uah_txt} грн)"


def _quote_tg_crypto(resolved, payable_uah, original_uah, currency):
    rates = crypto_rates.get_rates()
    payable = float(payable_uah or 0)
    original = float(original_uah or payable or 0)
    if payable <= 0:
        return {
            "ok": True,
            "amount": "0",
            "amount_display": "0",
            "rate_uah": None,
            "currency": currency,
        }
    use_fragment = fragment_auto_price_enabled()
    if use_fragment:
        snap = fragment_prices.fetch_fragment_prices()
        usd = fragment_prices.fragment_usd_for_tg_order(
            resolved.get("kind"),
            stars=resolved.get("stars") or 0,
            premium_months=resolved.get("premium_months") or 0,
            snapshot=snap,
        )
        if usd:
            marked = round(float(usd) * _fragment_markup_multiplier(), 8)
            if original > 0:
                marked = round(marked * max(0.0, payable / original), 8)
            if not math.isfinite(marked) or marked <= 0:
                return {"ok": False, "available": False, "error": "Невірна сума криптооплати", "currency": currency}
            quote = crypto_rates.quote_crypto_from_usd(marked, currency, rates=rates)
            if quote.get("ok"):
                try:
                    amount = float(quote.get("amount") or 0)
                except (TypeError, ValueError):
                    amount = 0.0
                if not math.isfinite(amount) or amount <= 0:
                    return {"ok": False, "available": False, "error": "Невірна сума криптооплати", "currency": currency}
                if quote.get("rate_uah") is None and currency == "USDT_TON":
                    usdt = rates.get("usdt_uah") or {}
                    if usdt.get("available"):
                        quote["rate_uah"] = float(usdt["rate"])
                return quote
    quote = crypto_rates.quote_crypto_from_uah(payable, currency, rates=rates)
    if quote.get("ok"):
        try:
            amount = float(quote.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        if payable > 0 and (not math.isfinite(amount) or amount <= 0):
            return {"ok": False, "available": False, "error": "Невірна сума криптооплати", "currency": currency}
    return quote


def _resolve_tg_crypto_payment(data, user_id, resolved, payable_uah, original_uah):
    currency = _crypto_method_code(data)
    if not currency:
        return None, "Оберіть спосіб криптооплати"
    wallet_row = None
    for row in _crypto_wallet_rows():
        if str(row[0] or "").upper() == currency:
            wallet_row = row
            break
    if not wallet_row:
        return None, "Криптогаманець не налаштовано"
    address = str(wallet_row[1] or "").strip()
    enabled = bool(wallet_row[3])
    memo = str(wallet_row[2] or "").strip()
    if not enabled or not address:
        return None, "Цей криптогаманець вимкнено"
    quote = _quote_tg_crypto(resolved, payable_uah, original_uah, currency)
    if not quote.get("ok"):
        return None, quote.get("error") or crypto_rates.UNAVAILABLE_BOTH

    receipt_url, url_err = _validate_receipt_url(data.get("receipt_url"))
    if url_err:
        return None, url_err
    image_bytes = None
    image_mime = None
    receipt_id = str(data.get("receipt_id") or "").strip()
    if receipt_id:
        image_bytes, image_mime, rec_err = _load_receipt_for_user(receipt_id, user_id)
        if rec_err:
            return None, rec_err
    elif data.get("receipt_image"):
        image_bytes, image_mime, rec_err = _decode_receipt_image_payload(
            data.get("receipt_image"),
            data.get("receipt_mime") or "",
        )
        if rec_err:
            return None, rec_err
        if image_bytes:
            receipt_id = _store_receipt(user_id, image_bytes, image_mime)
    tx_hash = _sanitize(str(data.get("crypto_tx_hash") or data.get("tx_hash") or ""), 128).strip()
    if tx_hash and not re.fullmatch(r"[A-Za-z0-9_\-:+/=]{6,128}", tx_hash):
        return None, "Невірний хеш транзакції"
    # Receipt is optional for crypto: payment is confirmed on-chain by the unique order memo.
    label = _format_crypto_admin_line(currency, quote.get("amount_display"), quote.get("rate_uah"), payable_uah)
    method = "crypto_gram" if currency == "GRAM" else "crypto_usdt_ton"
    return {
        "payment_bank": label,
        "payment_card_id": method,
        "payment_card_label": label,
        "receipt_url": receipt_url,
        "receipt_id": receipt_id,
        "requires_receipt": False,
        "is_monobank": False,
        "image_bytes": image_bytes,
        "image_mime": image_mime,
        "holder_name": "",
        "note": memo,
        "payment_method": method,
        "crypto_currency": currency,
        "crypto_amount": quote.get("amount_display") or "",
        "crypto_rate_uah": "" if quote.get("rate_uah") is None else f"{float(quote['rate_uah']):.6f}".rstrip("0").rstrip("."),
        "crypto_wallet_address": address,
        "crypto_tx_hash": tx_hash,
        "crypto_memo": memo,
        "crypto_quote": quote,
    }, None


def _persist_order_crypto_fields(order_id, pay_info):
    try:
        db_exec(
            "UPDATE orders SET payment_method=?, crypto_currency=?, crypto_amount=?, crypto_rate_uah=?, crypto_wallet_address=?, crypto_tx_hash=?, crypto_memo=? WHERE id=?",
            (
                pay_info.get("payment_method") or "card",
                pay_info.get("crypto_currency") or None,
                pay_info.get("crypto_amount") or None,
                pay_info.get("crypto_rate_uah") or None,
                pay_info.get("crypto_wallet_address") or None,
                pay_info.get("crypto_tx_hash") or None,
                pay_info.get("crypto_memo") or None,
                order_id,
            ),
        )
    except Exception as exc:
        logging.warning("failed to persist crypto order fields: %s", exc)


def _attach_crypto_payment_to_orders(orders):
    if not orders:
        return orders
    ids = [str(o.get("id") or "") for o in orders if o.get("id")]
    if not ids:
        return orders
    placeholders = ",".join("?" for _ in ids)
    try:
        rows = db_query(
            f"SELECT id, payment_method, crypto_currency, crypto_amount, crypto_rate_uah, crypto_wallet_address, crypto_tx_hash, crypto_memo FROM orders WHERE id IN ({placeholders})",
            tuple(ids),
        )
    except Exception:
        return orders
    by_id = {str(r[0]): r for r in rows or []}
    for order in orders:
        row = by_id.get(str(order.get("id") or ""))
        if not row:
            continue
        order["payment_method"] = row[1] or ""
        order["crypto_currency"] = row[2] or ""
        order["crypto_amount"] = row[3] or ""
        order["crypto_rate_uah"] = row[4] or ""
        order["crypto_wallet_address"] = row[5] or ""
        order["crypto_tx_hash"] = row[6] or ""
        order["crypto_memo"] = row[7] or ""
        if order["crypto_currency"] and order["crypto_amount"]:
            order["crypto_label"] = _format_crypto_admin_line(
                order["crypto_currency"],
                order["crypto_amount"],
                order["crypto_rate_uah"],
                order.get("amount"),
            )
        else:
            order["crypto_label"] = ""
    return orders


def _parse_multipart_body(body, content_type):
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = BytesParser(policy=_email_policy).parsebytes(header + (body or b""))
    fields = {}
    files = {}
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        name = part.get_param("name", header="Content-Disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        if filename:
            files[name] = {
                "filename": filename,
                "content_type": part.get_content_type(),
                "data": payload,
            }
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


_RECEIPT_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}


def _receipt_image_ext(mime):
    key = str(mime or "").split(";")[0].strip().lower()
    return _RECEIPT_MIME_EXT.get(key, "jpg")


def _try_send_admin_receipt(chat_id, caption, reply_markup, receipt_bytes, mime):
    ext = _receipt_image_ext(mime)
    mime = mime or "image/jpeg"
    filename = f"receipt.{ext}"
    photo_fields = {"chat_id": str(chat_id), "caption": caption}
    if reply_markup is not None:
        photo_fields["reply_markup"] = reply_markup
    try:
        _tg_api_request(
            "sendPhoto",
            fields=photo_fields,
            files={"photo": {"filename": filename, "mime": mime, "data": receipt_bytes}},
        )
        return True
    except Exception as photo_exc:
        logging.warning(f"sendPhoto receipt failed: {photo_exc}")
    doc_fields = {"chat_id": str(chat_id), "caption": caption}
    if reply_markup is not None:
        doc_fields["reply_markup"] = reply_markup
    try:
        _tg_api_request(
            "sendDocument",
            fields=doc_fields,
            files={"document": {"filename": filename, "mime": mime, "data": receipt_bytes}},
        )
        return True
    except Exception as doc_exc:
        logging.warning(f"sendDocument receipt failed: {doc_exc}")
    return False


def _tg_api_request(method, fields=None, files=None, timeout=8):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if files:
        boundary = "----NezukoForm" + secrets.token_hex(8)
        chunks = []
        for key, value in (fields or {}).items():
            chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8"))
        for key, fileinfo in files.items():
            filename = fileinfo.get("filename") or "receipt.jpg"
            mime = fileinfo.get("mime") or "application/octet-stream"
            chunks.append(
                (
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{filename}\"\r\n"
                    f"Content-Type: {mime}\r\n\r\n"
                ).encode("utf-8")
            )
            chunks.append(fileinfo.get("data") or b"")
            chunks.append(b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)
        req = urllib.request.Request(url, data=body)
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    else:
        body = urllib.parse.urlencode(fields or {}).encode()
        req = urllib.request.Request(url, data=body)
    return urllib.request.urlopen(req, timeout=timeout)


def _notify_admin_order(order_id, pack, player_id, amount, user_id, username, mix_packs_list=None, player_nick=None, payment_bank=None, receipt_url=None, receipt_bytes=None, receipt_mime=None, payment_card_label=None):
    row = db_query_one("SELECT notified_admin FROM orders WHERE id=?", (order_id,))
    if row and row[0]:
        return
    try:
        user_label_str = f"@{username}" if username else str(user_id)
        rise_marker = "⭐️ НАБІР ПІДЙОМ\n" if "Набір Підйом" in pack else ""
        if mix_packs_list:
            from collections import Counter
            counts = Counter(mix_packs_list)
            pack_lines = "\n".join([
                f"  • {strip_pack_display_name(p)} × {cnt} = {get_effective_price(p) * cnt} грн"
                if cnt > 1 else f"  • {strip_pack_display_name(p)} — {get_effective_price(p)} грн"
                for p, cnt in counts.items()
            ])
            pack_info = f"🎮 МІК UC ({len(mix_packs_list)} пак{'и' if len(mix_packs_list) > 1 else ''}):\n{pack_lines}"
        else:
            pack_info = f"🎁 {pack}"
        nick_line = f"\n🪪 Нік: {player_nick}" if player_nick else ""
        bank_label = payment_card_label or payment_bank
        bank_line = f"\n🏦 Банк: {bank_label}" if bank_label else ""
        receipt_line = f"\n📎 Квитанція: {receipt_url}" if receipt_url else ""
        gift_line = growth_features.gift_admin_lines(order_id, player_id)
        vip_badge = shop_plus.vip_badge_for_user(user_id)
        vip_line = f"{vip_badge}\n" if vip_badge else ""
        referral_paid = growth_features.order_referral_paid_uah(order_id)
        referral_line = ""
        if referral_paid > 0:
            original = round(float(amount or 0) + float(referral_paid), 2)
            referral_line = (
                f"\n👥 Реферальний баланс: −{referral_paid:.2f} грн"
                f"\n💵 До сплати карткою: {amount} грн (було {original:.2f} грн)"
            )
            if float(amount or 0) <= 0:
                referral_line += "\n✅ Повністю оплачено реферальним балансом"
        text = (f"💰 ОПЛАТА (Mini App)!\n{vip_line}{rise_marker}🆔 {order_id}\n👤 {user_label_str}\n{pack_info}\n🎮 ID: {player_id}{nick_line}\n💵 Сума: {amount} грн{referral_line}{bank_line}{receipt_line}{gift_line}")
        ok_btn = json.dumps({"inline_keyboard": [
            [
                {"text": "✅ Готово", "callback_data": f"ok_{order_id}"},
                {"text": "❌ Відхилити", "callback_data": f"no_{order_id}"},
            ],
            [{"text": "💬 Написати клієнту", "callback_data": f"msg_user:{user_id}:{order_id}"}],
        ]})
        if receipt_bytes:
            mime = receipt_mime or "image/jpeg"
            if len(text) <= 1024:
                if not _try_send_admin_receipt(MY_ID, text, ok_btn, receipt_bytes, mime):
                    fallback = text + "\n⚠️ Не вдалося прикріпити скрін квитанції"
                    _tg_api_request("sendMessage", fields={"chat_id": str(MY_ID), "text": fallback, "reply_markup": ok_btn})
            else:
                attached = _try_send_admin_receipt(
                    MY_ID, f"📎 Квитанція до замовлення {order_id}", None, receipt_bytes, mime
                )
                msg = text if attached else (text + "\n⚠️ Не вдалося прикріпити скрін квитанції")
                _tg_api_request("sendMessage", fields={"chat_id": str(MY_ID), "text": msg, "reply_markup": ok_btn})
        else:
            _tg_api_request("sendMessage", fields={"chat_id": MY_ID, "text": text, "reply_markup": ok_btn})
        db_exec("UPDATE orders SET notified_admin=1 WHERE id=?", (order_id,))
    except Exception as e:
        logging.warning(f"Не вдалося повідомити адміна: {e}")

def _notify_admin_ticket(ticket_id, user_id, username, category, message):
    try:
        user_label_str = f"@{username}" if username else str(user_id)
        text = (f"🎫 ТІКЕТ #{ticket_id}\n📂 Категорія: {category}\n"
                f"👤 {user_label_str} (ID: {user_id})\n\n💬 Повідомлення:\n{message}")
        reply_btn = json.dumps({"inline_keyboard": [[
            {"text": "✏️ Відповісти", "callback_data": f"tkt_reply_{ticket_id}"}
        ]]})
        params = urllib.parse.urlencode({"chat_id": MY_ID, "text": text, "reply_markup": reply_btn}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=params)
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        logging.warning(f"ticket notify error: {e}")

def get_all_points_shop_items():
    overrides = {r[0]: r[1] for r in db_query("SELECT item_id, cost FROM points_price_overrides")}
    hidden = {r[0] for r in db_query("SELECT item_id FROM hidden_points_items")}
    items = [dict(i, cost=overrides.get(i["id"], i["cost"]), is_custom=False) for i in POINTS_SHOP if i["id"] not in hidden]
    custom = db_query("SELECT id, name, cost, bonus_type FROM custom_points_items ORDER BY created_at")
    for c in custom:
        if c[0] not in hidden:
            items.append({"id": c[0], "name": c[1], "cost": c[2], "bonus_type": c[3], "is_custom": True})
    return items

def add_points(user_id, delta, reason="", notify=True):
    db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,0)", (user_id,))
    old_pts = get_points(user_id)
    db_exec("UPDATE user_points SET points=points+? WHERE user_id=?", (delta, user_id))
    db_exec("INSERT INTO user_points_tx (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
            (user_id, delta, reason, created_at_now()))
    new_pts = get_points(user_id)
    notify_text = None
    try:
        all_items = get_all_points_shop_items()
        newly_affordable = [i for i in all_items if i["cost"] <= new_pts and i["cost"] > old_pts]
        if newly_affordable:
            best = max(newly_affordable, key=lambda x: x["cost"])
            notify_text = (
                f"🎉 Вітаємо! Тепер у тебе вистачає балів!\n\n"
                f"🪙 Можна отримати: {best['name']}\n"
                f"💰 Потрібно: {best['cost']} балів\n\n"
                f"Відкрий Mini App → Сервіси → 🪙 Бали"
            )
            if notify:
                _send_tg_message_async(user_id, notify_text)
    except Exception as e:
        logging.warning(f"add_points push error: {e}")
    return notify_text

def get_points(user_id):
    r = db_query_one("SELECT points FROM user_points WHERE user_id=?", (user_id,))
    return r[0] if r else 0

def grant_achievement(user_id, ach_id):
    if ach_id not in ACHIEVEMENTS:
        return False
    existing = db_query_one("SELECT 1 FROM user_achievements WHERE user_id=? AND achievement_id=?", (user_id, ach_id))
    if existing:
        return False
    db_exec("INSERT OR IGNORE INTO user_achievements (user_id, achievement_id, granted_at) VALUES (?,?,?)",
            (user_id, ach_id, created_at_now()))
    ach = ACHIEVEMENTS[ach_id]
    total = db_query_one("SELECT COUNT(*) FROM user_achievements WHERE achievement_id=?", (ach_id,))[0]
    total_users = db_query_one("SELECT COUNT(DISTINCT user_id) FROM user_profile")[0] or 1
    pct = round(total / total_users * 100, 1)
    msg = (f"🏅 Нове досягнення!\n{ach['emoji']} {ach['name']}\n{ach['desc']}\n\n"
           f"👥 Отримали: {total} гравців ({pct}% від усіх)")
    _send_tg_message_async(user_id, msg)
    count = db_query_one("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (user_id,))[0]
    if count >= 20:
        grant_achievement(user_id, "collector")
    return True

def _remember_known_user(user_id, username=None):
    """Keep known_users in sync so @username search works before the first order."""
    if not user_id:
        return
    uname = ""
    if username is not None:
        uname = str(username or "").strip().lstrip("@")[:64]
    try:
        existing = db_query_one("SELECT username FROM known_users WHERE user_id=?", (user_id,))
        if uname:
            db_exec(
                "INSERT OR REPLACE INTO known_users (user_id, username, updated_at) VALUES (?,?,?)",
                (user_id, uname, created_at_now()),
            )
        elif existing:
            db_exec(
                "UPDATE known_users SET updated_at=? WHERE user_id=?",
                (created_at_now(), user_id),
            )
        else:
            db_exec(
                "INSERT OR IGNORE INTO known_users (user_id, username, updated_at) VALUES (?,?,?)",
                (user_id, None, created_at_now()),
            )
    except Exception as exc:
        logging.warning("could not save known_users row for %s: %s", user_id, exc)


def update_user_profile(user_id, username=None):
    today = datetime.now().strftime("%Y-%m-%d")
    profile = db_query_one("SELECT first_seen, last_login_date, consecutive_days FROM user_profile WHERE user_id=?", (user_id,))
    if not profile:
        db_exec("INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,1,?)",
                (user_id, created_at_now(), created_at_now(), today))
    else:
        last_date = profile[1] or ""
        cons = profile[2] or 0
        if last_date != today:
            try:
                last_dt = datetime.strptime(last_date, "%Y-%m-%d")
                diff = (datetime.now().date() - last_dt.date()).days
                cons = cons + 1 if diff == 1 else 1
            except:
                cons = 1
            db_exec("UPDATE user_profile SET last_seen=?, consecutive_days=?, last_login_date=? WHERE user_id=?",
                    (created_at_now(), cons, today, user_id))
        else:
            db_exec("UPDATE user_profile SET last_seen=? WHERE user_id=?", (created_at_now(), user_id))
    if username is not None:
        uname = str(username or "").strip().lstrip("@")[:64]
        if uname:
            try:
                db_exec("UPDATE user_profile SET username=? WHERE user_id=?", (uname, user_id))
            except Exception as exc:
                logging.warning("could not save username for %s: %s", user_id, exc)
    _remember_known_user(user_id, username=username)


def _username_from_webapp_request(handler, data=None) -> str:
    init_data = _init_data_from_request(handler, data)
    result = validate_telegram_init_data(init_data, TOKEN)
    if not result.get("ok"):
        return ""
    user_obj = result.get("user") or {}
    return str(user_obj.get("username") or "").strip()

def check_achievements(user_id):
    update_user_profile(user_id)
    profile = db_query_one("SELECT first_seen, consecutive_days FROM user_profile WHERE user_id=?", (user_id,))
    if not profile:
        return
    cons = profile[1] or 0
    if cons >= 7:
        grant_achievement(user_id, "daily7")
    try:
        first = datetime.strptime(profile[0][:10], "%Y-%m-%d")
        if (datetime.now() - first).days >= 30:
            grant_achievement(user_id, "loyal")
    except: pass

    done_orders = db_query("SELECT pack, created_at, amount FROM orders WHERE chat_id=? AND status='done'", (user_id,))
    done_count = len(done_orders)
    if done_count >= 1: grant_achievement(user_id, "novice")
    if done_count >= 5: grant_achievement(user_id, "regular")
    if done_count >= 15: grant_achievement(user_id, "vip")

    def _safe_int(v):
        try: return int(float(v or 0))
        except: return 0
    total_spent = sum(_safe_int(r[2]) for r in done_orders)
    if total_spent >= 1000: grant_achievement(user_id, "whale")
    if total_spent >= 10000: grant_achievement(user_id, "danger")

    for pack, cat_val, _ in done_orders:
        try:
            hour = int(cat_val[11:13])
            if 0 <= hour < 6: grant_achievement(user_id, "night_owl")
            if 7 <= hour < 9: grant_achievement(user_id, "early_bird")
        except: pass

    uc_orders = [r for r in done_orders if "UC" in r[0] and "Prime" not in r[0]]
    if len(uc_orders) >= 3: grant_achievement(user_id, "pubg_fan")

    from collections import Counter
    day_counts = Counter()
    for _, c_at, _ in done_orders:
        day_counts[(c_at or "")[:10]] += 1
    if any(v >= 5 for v in day_counts.values()):
        grant_achievement(user_id, "uc_addict")

    if done_count >= 5:
        times = sorted([r[1] for r in done_orders if r[1]])
        for i in range(len(times) - 4):
            try:
                t0 = datetime.strptime(times[i], "%Y-%m-%d %H:%M:%S")
                t4 = datetime.strptime(times[i+4], "%Y-%m-%d %H:%M:%S")
                if (t4 - t0).total_seconds() <= 3600:
                    grant_achievement(user_id, "rocket"); break
            except: pass

    refs = db_query_one("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (user_id,))
    ref_count = refs[0] if refs else 0
    if ref_count >= 10: grant_achievement(user_id, "recruiter")
    if ref_count >= 20: grant_achievement(user_id, "magnet")

    promo_count = db_query_one("SELECT COUNT(*) FROM used_promo_codes WHERE user_id=?", (user_id,))
    if promo_count and promo_count[0] >= 5: grant_achievement(user_id, "bonus_hunter")

    disc_count = db_query_one("SELECT COUNT(*) FROM user_bonuses WHERE user_id=? AND used=1 AND bonus_type LIKE 'discount%'", (user_id,))
    if disc_count and disc_count[0] >= 10: grant_achievement(user_id, "saver")

    wheel = db_query_one("SELECT consecutive_losses, paid_spin_count FROM wheel_data WHERE user_id=?", (user_id,))
    if wheel:
        if wheel[0] >= 3: grant_achievement(user_id, "unlucky")
        if wheel[1] >= 20: grant_achievement(user_id, "gambler")
        if wheel[1] >= 10: grant_achievement(user_id, "risky")

    top = db_query(f"SELECT chat_id FROM (SELECT chat_id, SUM({sql_amount_int('amount')}) as total FROM orders WHERE status='done' GROUP BY chat_id ORDER BY total DESC LIMIT 1)")
    if top and top[0][0] == user_id:
        grant_achievement(user_id, "legend")

def spin_wheel_random(prizes):
    total = sum(p["weight"] for p in prizes)
    r = secrets.SystemRandom().randint(1, total)
    cumulative = 0
    for prize in prizes:
        cumulative += prize["weight"]
        if r <= cumulative:
            return prize
    return prizes[-1]

_last_wheel_notify = {"delay": None, "messages": []}
_wheel_notify_lock = threading.Lock()


def schedule_wheel_notifications(user_id, messages):
    delay = float(WHEEL_NOTIFY_DELAY_SEC)
    msgs = [m for m in (messages or []) if m]
    with _wheel_notify_lock:
        _last_wheel_notify["delay"] = delay
        _last_wheel_notify["messages"] = list(msgs)

    def _send():
        for text in msgs:
            _send_tg_message(user_id, text)

    timer = threading.Timer(max(0.0, delay), _send)
    timer.daemon = True
    timer.start()
    return timer


def deliver_wheel_prize(user_id, username, prize, notify=True):
    ptype = prize["type"]
    messages = []
    if ptype == "points":
        points_msg = add_points(user_id, prize["value"], "Колесо фортуни", notify=False)
        grant_achievement(user_id, "lucky")
        messages.append(f"🎰 Колесо фортуни: {prize['name']}!\n+{prize['value']} балів нараховано!")
        if points_msg:
            messages.append(points_msg)
    elif ptype == "free_uc_30":
        db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                (user_id, "free_uc_30", 30, created_at_now()))
        grant_achievement(user_id, "lucky")
        if prize.get("rarity") == "legendary":
            grant_achievement(user_id, "jackpot")
        messages.append("🎰 Колесо фортуни: 30 UC! Кнопка з'явиться в меню 🎁")
    elif ptype == "free_uc_60":
        db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                (user_id, "free_uc_60", 60, created_at_now()))
        grant_achievement(user_id, "lucky")
        if prize.get("rarity") == "legendary":
            grant_achievement(user_id, "jackpot")
        messages.append("🎰 Колесо фортуни: 60 UC! Кнопка з'явиться в меню 🎁")
    elif ptype == "random_discount_small":
        pct = random.choice([1, 2])
        bt = f"discount_small_{pct}"
        db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                (user_id, bt, pct, created_at_now()))
        grant_achievement(user_id, "lucky")
        messages.append(f"🎰 Колесо фортуни: Знижка {pct}% на малі UC паки!")
    elif ptype == "nothing":
        db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (user_id,))
        db_exec("UPDATE wheel_data SET consecutive_losses=consecutive_losses+1 WHERE user_id=?", (user_id,))
        threading.Thread(target=check_achievements, args=(user_id,), daemon=True).start()
        messages.append("🎰 Колесо фортуни: Нічого не випало. Спробуй наступного разу!")
        if notify:
            for text in messages:
                _send_tg_message_async(user_id, text)
        return messages
    db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (user_id,))
    db_exec("UPDATE wheel_data SET consecutive_losses=0 WHERE user_id=?", (user_id,))
    if notify:
        for text in messages:
            _send_tg_message_async(user_id, text)
    return messages


# ─── SERVICE VISIBILITY (admin can hide services from users) ─────────────────
SERVICE_VISIBILITY_SETTING = "hidden_services"
SERVICE_UNAVAILABLE_MSG = "Ця послуга тимчасово недоступна"

# (key, Ukrainian label, group key, group label)
SERVICE_VISIBILITY_CATALOG = [
    ("uc", "💸 PUBG UC", "shop", "Товари магазину"),
    ("prime", "👑 Prime", "shop", "Товари магазину"),
    ("prime_plus", "👑 Prime Plus", "shop", "Товари магазину"),
    ("rise", "⭐️ Набори Підйом", "shop", "Товари магазину"),
    ("rp", "👑 Royal Pass (RP)", "shop", "Товари магазину"),
    ("rp_plus", "👑 Royal Pass Plus (RP+)", "shop", "Товари магазину"),
    ("bonus_pass", "🎁 Бонус Пасс", "shop", "Товари магазину"),
    ("vip", "👑 VIP-підписка", "shop", "Товари магазину"),
    ("tg_stars", "⭐ Зірки Telegram", "shop", "Товари магазину"),
    ("tg_premium", "💎 Telegram Premium", "shop", "Товари магазину"),
    ("bonus", "🎁 Бонуси та промокоди", "services", "Сервіси"),
    ("wheel", "🎰 Рулетка", "services", "Сервіси"),
    ("points", "🪙 Магазин балів", "services", "Сервіси"),
    ("stars_points", "⭐ Бали за зірки", "services", "Сервіси"),
    ("referral", "👥 Реферальна програма", "services", "Сервіси"),
    ("top", "🏆 Топ донатерів", "services", "Сервіси"),
    ("reviews", "🌟 Відгуки", "services", "Сервіси"),
    ("support", "🆘 Підтримка (тікети)", "services", "Сервіси"),
    ("calc", "🧮 UC Калькулятор", "services", "Сервіси"),
    ("policy", "📄 Політика", "services", "Сервіси"),
    ("help", "ℹ️ Допомога", "services", "Сервіси"),
    ("achievements", "🏅 Досягнення", "profile", "Профіль та інше"),
    ("checkin", "📅 Щоденна відмітка (чек-ін)", "profile", "Профіль та інше"),
    ("donate", "💖 Підтримати бота (донати)", "profile", "Профіль та інше"),
]
SERVICE_VISIBILITY_KEYS = [row[0] for row in SERVICE_VISIBILITY_CATALOG]
SHOP_SERVICE_KEYS = [row[0] for row in SERVICE_VISIBILITY_CATALOG if row[2] == "shop"]
_service_visibility_lock = threading.Lock()

_SERVICE_UNAVAILABLE_TEXT = {
    "uk": "⛔ Ця послуга тимчасово недоступна.",
    "ru": "⛔ Эта услуга временно недоступна.",
    "en": "⛔ This service is temporarily unavailable.",
}


def get_hidden_services() -> set:
    raw = get_setting(SERVICE_VISIBILITY_SETTING, "")
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except Exception:
        return set()
    if isinstance(data, dict):
        data = [k for k, v in data.items() if v]
    if not isinstance(data, list):
        return set()
    return {str(k) for k in data if str(k) in SERVICE_VISIBILITY_KEYS}


# Services switched off in code by the owner, regardless of admin visibility settings.
FORCE_DISABLED_SERVICES = {"stars_points"}


def is_service_hidden(key: str) -> bool:
    if not key:
        return False
    if key in FORCE_DISABLED_SERVICES:
        return True
    return key in get_hidden_services()


def is_service_visible(key: str) -> bool:
    return not is_service_hidden(key)


def service_visibility_map() -> dict:
    hidden = get_hidden_services() | FORCE_DISABLED_SERVICES
    return {k: (k not in hidden) for k in SERVICE_VISIBILITY_KEYS}


def service_visibility_public_payload() -> dict:
    hidden = get_hidden_services() | FORCE_DISABLED_SERVICES
    return {
        "ok": True,
        "hidden": [k for k in SERVICE_VISIBILITY_KEYS if k in hidden],
        "visible": {k: (k not in hidden) for k in SERVICE_VISIBILITY_KEYS},
    }


def service_visibility_admin_payload() -> dict:
    hidden = get_hidden_services() | FORCE_DISABLED_SERVICES
    return {
        "ok": True,
        "hidden": [k for k in SERVICE_VISIBILITY_KEYS if k in hidden],
        "services": [
            {
                "key": key,
                "label": label,
                "group": group,
                "group_label": group_label,
                "visible": key not in hidden,
            }
            for key, label, group, group_label in SERVICE_VISIBILITY_CATALOG
        ],
    }


def _coerce_visibility_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on", "visible", "shown"):
        return True
    if text in ("0", "false", "no", "off", "hidden"):
        return False
    return None


def update_service_visibility(data) -> tuple:
    """Apply admin changes. Returns (ok, error)."""
    if not isinstance(data, dict):
        return False, "Невірні дані"
    changes = {}
    if "key" in data:
        key = str(data.get("key") or "").strip()
        if key not in SERVICE_VISIBILITY_KEYS:
            return False, "Невідома послуга"
        vis = _coerce_visibility_bool(data.get("visible", True))
        if vis is None:
            return False, "Невірне значення видимості"
        changes[key] = vis
    services = data.get("services")
    if isinstance(services, dict):
        for key, value in services.items():
            key = str(key).strip()
            if key not in SERVICE_VISIBILITY_KEYS:
                return False, "Невідома послуга"
            vis = _coerce_visibility_bool(value)
            if vis is None:
                return False, "Невірне значення видимості"
            changes[key] = vis
    elif isinstance(services, list):
        for item in services:
            if not isinstance(item, dict):
                return False, "Невірні дані"
            key = str(item.get("key") or "").strip()
            if key not in SERVICE_VISIBILITY_KEYS:
                return False, "Невідома послуга"
            vis = _coerce_visibility_bool(item.get("visible", True))
            if vis is None:
                return False, "Невірне значення видимості"
            changes[key] = vis
    if isinstance(data.get("hidden"), list):
        wanted = {str(k).strip() for k in data["hidden"]}
        if wanted - set(SERVICE_VISIBILITY_KEYS):
            return False, "Невідома послуга"
        for key in SERVICE_VISIBILITY_KEYS:
            changes[key] = key not in wanted
    if not changes:
        return False, "Немає змін"
    with _service_visibility_lock:
        hidden = get_hidden_services()
        for key, vis in changes.items():
            if vis:
                hidden.discard(key)
            else:
                hidden.add(key)
        set_setting(SERVICE_VISIBILITY_SETTING, json.dumps(sorted(hidden), ensure_ascii=False))
    return True, None


def service_key_for_pack(pack) -> str:
    name = str(pack or "")
    if not name:
        return ""
    if name in PACKS:
        return "uc"
    if name in PRIME_PACKS:
        return "prime"
    if name in PRIME_PLUS_PACKS:
        return "prime_plus"
    if name in RISE_PACKS:
        return "rise"
    if name in RP_PACKS:
        return "rp_plus" if ("Plus" in name or "RP+" in name) else "rp"
    if name in BONUS_PASS_PACKS:
        return "bonus_pass"
    if shop_plus.is_vip_pack(name):
        return "vip"
    if "Stars (бонус)" in name:
        return "tg_stars"
    if "UC Free (бонус)" in name:
        return "bonus"
    return ""


def hidden_service_for_packs(packs) -> str:
    for pack in packs or []:
        key = service_key_for_pack(pack)
        if key and is_service_hidden(key):
            return key
    return ""


def service_unavailable_text(uid=None, lang=None) -> str:
    try:
        code = lang or (i18n.get_user_lang(uid) if uid else "uk")
    except Exception:
        code = "uk"
    return _SERVICE_UNAVAILABLE_TEXT.get(code, _SERVICE_UNAVAILABLE_TEXT["uk"])


def _reject_hidden_service(handler, key) -> bool:
    if key and is_service_hidden(key):
        _json_response(handler, {"ok": False, "error": SERVICE_UNAVAILABLE_MSG, "service_hidden": key}, 403)
        return True
    return False


_MAIN_KB_SERVICE_BY_BTN = {
    "btn_top": "top",
    "btn_achs": "achievements",
    "btn_promo": "bonus",
    "btn_referral": "referral",
    "btn_stars": "stars_points",
    "btn_calc": "calc",
    "btn_policy": "policy",
    "btn_donate": "donate",
    "btn_support": "support",
}
_SHOP_KB_SERVICE_BY_BTN = {
    "btn_buy_uc": "uc",
    "btn_prime": "prime",
    "btn_prime_plus": "prime_plus",
    "btn_rise": "rise",
    "btn_bonus_pass": "bonus_pass",
}


def _all_shop_services_hidden() -> bool:
    hidden = get_hidden_services()
    return all(k in hidden for k in SHOP_SERVICE_KEYS)


def _filter_kb_rows(rows, hidden_labels):
    out = []
    for row in rows:
        kept = [b for b in row if b not in hidden_labels]
        if kept:
            out.append(kept)
    return out


def _hidden_main_labels():
    labels = set()
    for btn, key in _MAIN_KB_SERVICE_BY_BTN.items():
        if is_service_hidden(key):
            labels.add(i18n.BOT["uk"][btn] if "uk" in i18n.BOT else None)
    if _all_shop_services_hidden():
        labels.add(i18n.BOT["uk"]["btn_shop"])
    labels.discard(None)
    return labels


def _hidden_shop_labels():
    labels = set()
    for btn, key in _SHOP_KB_SERVICE_BY_BTN.items():
        if is_service_hidden(key):
            labels.add(i18n.BOT["uk"][btn])
    if is_service_hidden("rp") and is_service_hidden("rp_plus"):
        labels.add(i18n.BOT["uk"]["btn_rp"])
    return labels

class PolicyHandler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", _cors_origin(self))
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Telegram-Init-Data, X-Admin-Token, X-App-Lang")
            self.send_header("Vary", "Origin")
            self.end_headers()
        except Exception as _ex:
            logging.error(f"do_OPTIONS unhandled: {_ex}", exc_info=True)

    def do_GET(self):
        try:
            self._do_GET_inner()
        except Exception as _ex:
            logging.error(f"do_GET unhandled: {_ex}", exc_info=True)
            try: _json_response(self, {"ok": False, "error": "Внутрішня помилка сервера"}, 500)
            except Exception: pass

    def _do_GET_inner(self):
        path = self.path.split("?")[0]
        query = self.path[len(path)+1:] if "?" in self.path else ""
        params = dict(urllib.parse.parse_qsl(query))
        ip = _get_client_ip(self)

        if _ip_is_blocked(ip):
            if path.startswith("/api/"):
                _json_response(self, {"ok": False, "error": "Доступ заборонено."}, 403); return
            self.send_response(403); self.end_headers(); return
        _STATIC_IMG_SET = {"/favicon.ico","/nezuko.png","/nezuko_bg.png","/nezuko_bg_morning.jpg","/nezuko_bg_day.jpg","/nezuko_bg_evening.jpg","/nezuko_bg_night.jpg","/uc_icon.png","/prime_crown.png","/points_coin.png","/nezuko_love.png","/crate_icon.png","/nezuko_pubg_banner.png","/nezuko_tg_gifts_banner.png","/gift_easter.png","/gift_april.png","/gift_patrick.png","/gift_march8.png","/gift_valentine.png","/gift_loveu.png","/gift_xmas_bear.png","/gift_xmas_tree.png","/price_uc_banner.jpg","/uc_packs_banner.jpg","/rp.png","/rp_plus.png","/bonus_pass.png","/vip_squad.png","/vip_conqueror.png","/vip_emperor.png","/tg_stars.png","/tg_premium.png"}
        if path not in _STATIC_IMG_SET:
            if not _rl_allow(f"ip-get:{ip}", 200, 60):
                if path.startswith("/api/"):
                    _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте."}, 429); return
                self.send_response(429); self.end_headers(); return

        if path == "/favicon.ico":
            self.send_response(204); self.end_headers(); return

        _STATIC_IMAGES = {
            "nezuko_bg.png","nezuko_bg_morning.jpg","nezuko_bg_day.jpg","nezuko_bg_evening.jpg","nezuko_bg_night.jpg","nezuko.png","uc_icon.png","prime_crown.png",
            "points_coin.png","nezuko_love.png","crate_icon.png",
            "nezuko_pubg_banner.png","nezuko_tg_gifts_banner.png",
            "gift_easter.png","gift_april.png","gift_patrick.png","gift_march8.png",
            "gift_valentine.png","gift_loveu.png","gift_xmas_bear.png","gift_xmas_tree.png",
            "price_uc_banner.jpg","uc_packs_banner.jpg","rp.png","rp_plus.png","bonus_pass.png",
            "vip_squad.png","vip_conqueror.png","vip_emperor.png",
            "tg_stars.png","tg_premium.png",
        }
        if path in ("/nezuko.png", "/nezuko_bg.png", "/uc_icon.png", "/prime_crown.png", "/points_coin.png", "/nezuko_love.png", "/crate_icon.png") or path.lstrip("/") in _STATIC_IMAGES:
            fname = path.lstrip("/")
            img_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "attached_assets", fname)
            if os.path.exists(img_path):
                with open(img_path, "rb") as f:
                    data = f.read()
                mime = "image/jpeg" if fname.lower().endswith((".jpg", ".jpeg")) else "image/png"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404); self.end_headers()
            return

        if path in ("/", ""):
            self.send_response(302)
            self.send_header("Location", "/app")
            self.end_headers()
            return

        if path == "/app":
            _html_response(self, _load_miniapp_html()); return

        if path == "/api/policy":
            requested = (params.get("lang") or "").strip().lower()
            user_id, _auth_err = _optional_webapp_user(self, params=params)
            if i18n.is_supported_lang(requested):
                lang = requested
            else:
                header_lang = (self.headers.get("X-App-Lang") or "").strip()
                if i18n.is_supported_lang(header_lang):
                    lang = header_lang
                elif user_id:
                    lang = i18n.get_user_lang(user_id)
                else:
                    lang = "uk"
            _json_response(self, {"ok": True, "lang": lang, "policy": policy_text_for_display(get_policy_text(lang=lang))}); return

        if path == "/api/user/language":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            _json_response(self, {"ok": True, "lang": i18n.get_user_lang(user_id)}); return

        if path == "/api/admin/heartbeat":
            if _ip_is_blocked(ip):
                _json_response(self, {"ok": False}, 403); return
            if not _rl_allow(f"heartbeat:{ip}", 30, 60):
                _json_response(self, {"ok": False}, 429); return
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            global admin_last_seen
            admin_last_seen = time.time()
            _json_response(self, {"ok": True}); return

        if path == "/api/public-profile":
            # Note: ?user_id= here is the TARGET profile, not the caller, so do not
            # compare it with the signed initData user.
            _pp_auth = validate_telegram_init_data(_init_data_from_request(self), TOKEN)
            _pp_authenticated = bool(_pp_auth.get("ok"))
            try:
                target_id = int(params.get("user_id", 0))
            except Exception:
                target_id = 0
            target_username = (params.get("username") or "").strip()
            if not target_id and target_username:
                target_id = _admin_lookup_user_id(target_username)
            if not target_id:
                _json_response(self, {"ok": False, "error": "Користувача не знайдено. Введіть коректний @тег або Telegram ID"}); return
            done_orders = db_query("SELECT pack, amount FROM orders WHERE chat_id=? AND status='done'", (target_id,))
            def _si2(v):
                try: return int(float(v or 0))
                except: return 0
            total_spent = sum(_si2(r[1]) for r in done_orders)
            badge = get_spend_badge(total_spent)
            earned_rows = db_query("SELECT achievement_id FROM user_achievements WHERE user_id=?", (target_id,))
            achs = []
            for row_a in earned_rows:
                aid = row_a[0]
                if aid in ACHIEVEMENTS:
                    a = ACHIEVEMENTS[aid]
                    achs.append({"id": aid, "emoji": a["emoji"], "name": a["name"]})
            username = _admin_username_for_user(target_id)
            if not _pp_authenticated:
                # Unauthenticated callers see the public badge/achievements only,
                # never exact spend or order counts.
                _json_response(self, {
                    "ok": True, "user_id": target_id,
                    "username": username,
                    "badge": badge,
                    "achievements": achs,
                    "ach_count": len(achs),
                }); return
            _json_response(self, {
                "ok": True, "user_id": target_id,
                "username": username,
                "total_orders": len(done_orders),
                "total_spent": total_spent,
                "badge": badge,
                "achievements": achs,
                "ach_count": len(achs),
            }); return

        if path == "/api/admin/user-full":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            query_raw = (params.get("query") or "").strip().lstrip("@")
            if not query_raw:
                _json_response(self, {"ok": False, "error": "Введіть @тег або ID"}); return
            target_id2 = _admin_lookup_user_id(query_raw)
            if not target_id2:
                _json_response(self, {"ok": False, "error": "Користувача не знайдено в базі"}); return
            profile2 = db_query_one("SELECT first_seen, last_seen, consecutive_days FROM user_profile WHERE user_id=?", (target_id2,))
            orders2 = db_query("SELECT id, pack, status, player_id, created_at, amount, payment_bank FROM orders WHERE chat_id=? ORDER BY created_at DESC, id DESC", (target_id2,))
            points_row2 = db_query_one("SELECT points FROM user_points WHERE user_id=?", (target_id2,))
            bonuses2 = db_query("SELECT id, bonus_type, bonus_value, used, created_at FROM user_bonuses WHERE user_id=? ORDER BY id DESC", (target_id2,))
            purge_discontinued_tg_gifts_from_cart()
            cart2 = db_query("SELECT id, pack, added_at FROM cart WHERE user_id=? ORDER BY id DESC", (target_id2,))
            achievements2 = db_query("SELECT achievement_id FROM user_achievements WHERE user_id=?", (target_id2,))
            is_banned2 = bool(db_query_one("SELECT user_id FROM banned_users WHERE user_id=?", (target_id2,)))
            username2 = _admin_username_for_user(target_id2)
            def _si3(v):
                try: return int(float(v or 0))
                except: return 0
            total_spent2 = sum(_si3(r[5]) for r in orders2 if r[2] == "done")
            _json_response(self, {
                "ok": True,
                "user_id": target_id2,
                "username": username2,
                "is_banned": is_banned2,
                "profile": {"first_seen": (profile2[0] if profile2 else ""), "last_seen": (profile2[1] if profile2 else ""), "consecutive_days": (profile2[2] if profile2 else 0)} if profile2 else None,
                "total_spent": total_spent2,
                "orders": [{"id": r[0], "pack": r[1], "status": r[2], "player_id": r[3], "created_at": (r[4] or "")[:16], "amount": r[5] or "?", "payment_bank": r[6] or ""} for r in orders2],
                "points": points_row2[0] if points_row2 else 0,
                "bonuses": [{"id": r[0], "bonus_type": r[1], "value": r[2], "used": bool(r[3]), "created_at": (r[4] or "")[:16]} for r in bonuses2],
                "cart": [
                    {"id": r[0], "pack": r[1], "added_at": (r[2] or "")[:16]}
                    for r in cart2
                    if is_sellable_cart_pack(r[1])
                ],
                "achievements": [r[0] for r in achievements2],
            }); return

        if path == "/api/admin/cards":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            cards = _payment_card_rows(active_only=False)
            _json_response(self, {"ok": True, "cards": [{
                "id": r[0],
                "bank_name": r[1],
                "card_number": r[2],
                "is_active": bool(r[3]),
                "added_at": (r[4] or "")[:16],
                "holder_name": (r[5] if len(r) > 5 else "") or "",
                "note": (r[6] if len(r) > 6 else "") or "",
                "is_monobank": _is_monobank_name(r[1]) or str(r[2] or "") == str(PAYMENT_CARD),
            } for r in cards], "monobank": _monobank_checkout_card()}); return

        if path == "/api/payment-cards":
            _json_response(self, {"ok": True, "cards": _public_checkout_cards()}); return

        if path == "/api/admin/crypto-wallets":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, {
                "ok": True,
                "wallets": _admin_crypto_wallets_payload(),
                "fragment": fragment_prices.public_fragment_payload(),
                "fragment_auto_price_enabled": fragment_auto_price_enabled(),
                "fragment_markup_pct": fragment_markup_pct(),
            }); return

        if path == "/api/admin/fragment-delivery":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            fd_payload = fragment_delivery.admin_status()
            fd_payload["owner_notifications"] = owner_alerts.settings()
            _json_response(self, fd_payload); return

        if path == "/api/admin/fragment-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            force = str(params.get("refresh") or "").strip() in ("1", "true", "yes")
            snap = fragment_prices.fetch_fragment_prices(force=force)
            payload = fragment_prices.public_fragment_payload(snap)
            payload["fragment_auto_price_enabled"] = fragment_auto_price_enabled()
            payload["fragment_markup_pct"] = fragment_markup_pct()
            payload["stars_rate_effective"] = get_effective_stars_rate()
            payload["premium_packs_effective"] = get_effective_premium_packs()
            _json_response(self, payload); return

        if path == "/api/orders":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            rows = db_query(
                "SELECT id, pack, status, player_id, created_at, amount, player_nick, payment_bank FROM orders WHERE chat_id=? ORDER BY created_at DESC, id DESC LIMIT 20",
                (user_id,)
            )
            orders = [{"id": r[0], "pack": r[1], "status": r[2], "player_id": r[3],
                       "created_at": (r[4] or "")[:16], "amount": r[5] or "?", "player_nick": r[6] or "", "payment_bank": r[7] or ""} for r in rows]
            orders = growth_features.attach_referral_payment_to_orders(growth_features.attach_gifts_to_orders(orders))
            orders = customer_features.attach_order_progress(orders)
            _json_response(self, {"orders": orders}); return

        if path == "/api/all-orders":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            rows = db_query(
                "SELECT id, pack, status, player_id, created_at, amount, player_nick, payment_bank FROM orders WHERE chat_id=? ORDER BY created_at DESC, id DESC",
                (user_id,)
            )
            orders = [{"id": r[0], "pack": r[1], "status": r[2], "player_id": r[3],
                       "created_at": (r[4] or "")[:16], "amount": r[5] or "?", "player_nick": r[6] or "", "payment_bank": r[7] or ""} for r in rows]
            orders = growth_features.attach_referral_payment_to_orders(growth_features.attach_gifts_to_orders(orders))
            orders = customer_features.attach_order_progress(orders)
            _json_response(self, {"orders": orders}); return

        if path == "/api/checkout-discounts":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            pack = str(params.get("pack") or "")
            mix_raw = params.get("mix_packs")
            mix_packs = None
            if mix_raw:
                try:
                    mix_packs = json.loads(mix_raw) if isinstance(mix_raw, str) else mix_raw
                except Exception:
                    _json_response(self, {"ok": False, "error": "Невірний мікс"}, 400); return
            packs, pack_err = _checkout_packs_from_request(pack, mix_packs)
            if pack_err:
                _json_response(self, {"ok": False, "error": pack_err}, 400); return
            payload = list_checkout_discount_options(user_id, packs)
            status = 200 if payload.get("ok") else 400
            _json_response(self, payload, status); return

        if path == "/api/bonuses":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            try:
                bonuses_raw = db_query("SELECT bonus_type, bonus_value, min_uc, max_uc, min_amount FROM user_bonuses WHERE user_id=? AND used=0", (user_id,))
            except Exception:
                bonuses_raw = [
                    (bt, bv, min_uc, max_uc, 0)
                    for bt, bv, min_uc, max_uc in db_query(
                        "SELECT bonus_type, bonus_value, min_uc, max_uc FROM user_bonuses WHERE user_id=? AND used=0",
                        (user_id,),
                    )
                ]
            ref_disc = db_query("SELECT id FROM ref_discounts WHERE user_id=?", (user_id,))
            result = []
            counts = {}
            discount_meta = {}
            for bt, bv, min_uc, max_uc, min_amount in bonuses_raw:
                if bt.startswith("discount_custom_"):
                    pct = 0
                    try: pct = int(bt.split("_")[2])
                    except: pass
                    label = _custom_discount_bonus_name(pct, min_uc, max_uc)
                    result.append({
                        "type": bt,
                        "name": label,
                        "count": 1,
                        "min_uc": min_uc or 0,
                        "max_uc": max_uc or 0,
                        "min_amount": min_amount or 0,
                    })
                elif str(bt or "").startswith("discount_"):
                    meta = discount_meta.setdefault(bt, {"count": 0, "min_amount": None})
                    meta["count"] += 1
                    needed = int(min_amount or 0)
                    if meta["min_amount"] is None:
                        meta["min_amount"] = needed
                    else:
                        meta["min_amount"] = min(int(meta["min_amount"] or 0), needed)
                else:
                    counts[bt] = counts.get(bt, 0) + 1
            for bt, meta in discount_meta.items():
                result.append({
                    "type": bt,
                    "name": BONUS_TYPES.get(bt, bt),
                    "count": meta["count"],
                    "min_amount": int(meta["min_amount"] or 0),
                })
            for bt, cnt in counts.items():
                result.append({"type": bt, "name": BONUS_TYPES.get(bt, bt), "count": cnt})
            if ref_disc:
                result.append({"type": "ref_discount", "name": "Реферальна знижка 1%", "count": len(ref_disc)})
            _json_response(self, {"bonuses": result}); return

        if path == "/api/top":
            rows = db_query(
                f"SELECT MAX(user) as user, chat_id, SUM({sql_amount_int('amount')}) as total "
                "FROM orders WHERE status='done' GROUP BY chat_id ORDER BY total DESC LIMIT 10"
            )
            top = []
            for i, r in enumerate(rows):
                name = f"@{r[0]}" if r[0] else f"ID {r[1]}"
                top.append({"rank": i+1, "name": name, "total": r[2]})
            _json_response(self, {"top": top}); return

        if path == "/api/achievements":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            earned_rows = db_query("SELECT achievement_id, granted_at FROM user_achievements WHERE user_id=?", (user_id,))
            earned = {r[0]: r[1] for r in earned_rows}
            count_rows = db_query("SELECT achievement_id, COUNT(*) FROM user_achievements GROUP BY achievement_id")
            counts = {r[0]: r[1] for r in count_rows}
            total_users_row = db_query_one("SELECT COUNT(DISTINCT user_id) FROM user_profile")
            total_users = (total_users_row[0] if total_users_row else 0) or 1
            result = []
            for aid, ach in ACHIEVEMENTS.items():
                total = counts.get(aid, 0)
                pct = round(total / total_users * 100, 1)
                result.append({
                    "id": aid, "emoji": ach["emoji"], "name": ach["name"],
                    "desc": ach["desc"] if aid in earned else "???",
                    "hint": ach["hint"], "manual": ach["manual"],
                    "earned": aid in earned, "granted_at": (earned.get(aid) or "")[:10],
                    "count": total, "percent": pct
                })
            _json_response(self, {"achievements": result}); return

        if path == "/api/profile":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            try:
                shop_plus.maybe_grant_vip_weekly_spin(user_id)
            except Exception as vip_spin_exc:
                logging.warning("vip weekly spin on profile failed: %s", vip_spin_exc)
            cached_profile = get_user_read_cache(user_id, "profile")
            if cached_profile is not None:
                _json_response(self, cached_profile); return
            update_user_profile(user_id, username=_username_from_webapp_request(self, data=None) or None)
            profile = db_query_one("SELECT first_seen, last_seen, consecutive_days FROM user_profile WHERE user_id=?", (user_id,))
            done_orders = db_query("SELECT pack, amount FROM orders WHERE chat_id=? AND status='done'", (user_id,))
            total_orders = len(done_orders)
            def _si(v):
                try: return int(float(v or 0))
                except: return 0
            total_spent = sum(_si(r[1]) for r in done_orders)
            total_uc = 0
            for pack, _ in done_orders:
                total_uc += growth_features.uc_amount_from_pack(pack)
            points = get_points(user_id)
            ach_count = db_query_one("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (user_id,))[0]
            badge = get_spend_badge(total_spent)
            payload = {
                "ok": True, "user_id": user_id,
                "first_seen": (profile[0] if profile else "")[:10],
                "consecutive_days": (profile[2] if profile else 0),
                "total_orders": total_orders, "total_spent": total_spent,
                "total_uc": total_uc, "points": points, "achievements": ach_count,
                "badge": badge,
                "checkin": growth_features.get_checkin_status(user_id),
                "growth": growth_features.growth_public_settings(),
                "vip": shop_plus.get_user_vip(user_id),
                "referral_balance_uah": growth_features.get_referral_balance(user_id).get("balance_uah") or 0,
                "gift_balance_uah": gift_certificates.get_balance(user_id),
                "vip_catalog": shop_plus.vip_public_catalog(),
                "vip_intro": shop_plus.vip_program_intro(),
                "vip_terms": shop_plus.vip_program_terms(),
                "leaderboard": shop_plus.monthly_leaderboard(user_id),
                "lang": i18n.get_user_lang(user_id),
                "review_discount_available": review_discount_available(user_id),
                "review_discount_pct": REVIEW_DISCOUNT_PCT if review_discount_available(user_id) else 0,
            }
            set_user_read_cache(user_id, "profile", payload)
            _json_response(self, payload); return

        if path == "/api/points":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            pts = get_points(user_id)
            _json_response(self, {"ok": True, "points": pts}); return

        if path == "/api/points/shop":
            _json_response(self, {"ok": True, "items": get_all_points_shop_items()}); return

        if path == "/api/online-count":
            cutoff = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            count = db_query_one("SELECT COUNT(*) FROM user_profile WHERE last_seen >= ?", (cutoff,))
            _json_response(self, {"online": count[0] if count else 0}); return

        if path == "/api/nezuko-mood":
            _json_response(self, {"ok": True, "mood": get_nezuko_mood()}); return

        if path == "/api/sse":
            user_id, _auth_err = _optional_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                last_notif_id = 0
                while True:
                    try:
                        payload = {}
                        snapshot = get_sse_shared_snapshot()
                        payload["online"] = snapshot.get("online", 0)
                        payload["mood"] = snapshot.get("mood")
                        notifs = []
                        if user_id:
                            rows2 = db_query(
                                "SELECT id, type, message FROM notifications WHERE user_id=? AND read=0 AND id>? ORDER BY id ASC LIMIT 5",
                                (user_id, last_notif_id))
                            if rows2:
                                notifs = [{"id": r[0], "type": r[1], "message": r[2]} for r in rows2]
                                ids2 = tuple(r[0] for r in rows2)
                                last_notif_id = ids2[-1]
                                ph2 = ",".join(["?"] * len(ids2))
                                db_exec(f"UPDATE notifications SET read=1 WHERE user_id=? AND id IN ({ph2})", (user_id, *ids2))
                        payload["notifications"] = notifs
                        payload = i18n.localize_payload(payload, _request_lang(self))
                        msg = "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        raise
                    except OSError:
                        raise
                    except Exception as sse_exc:
                        logging.warning("sse tick failed: %s", sse_exc)
                    time.sleep(5)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        if path == "/api/wheel/status":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            try:
                shop_plus.maybe_grant_vip_weekly_spin(user_id)
            except Exception as vip_spin_exc:
                logging.warning("vip weekly spin on wheel status failed: %s", vip_spin_exc)
            wheel = db_query_one("SELECT last_free_spin FROM wheel_data WHERE user_id=?", (user_id,))
            can_spin = True
            seconds_left = 0
            if wheel and wheel[0]:
                try:
                    last = datetime.strptime(wheel[0], "%Y-%m-%d %H:%M:%S")
                    diff = (datetime.now() - last).total_seconds()
                    if diff < 86400:
                        can_spin = False
                        seconds_left = int(86400 - diff)
                except: pass
            has_extra = bool(db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin' AND used=0 LIMIT 1", (user_id,)))
            channel = shop_plus.check_channel_subscription(user_id)
            _json_response(self, {
                "can_spin_free": can_spin or has_extra,
                "has_extra_spin": has_extra,
                "seconds_left": seconds_left,
                "prizes": FREE_WHEEL_PRIZES,
                "paid_prizes": PAID_WHEEL_PRIZES,
                "paid_wheel_price": get_paid_wheel_price(),
                "channel_gate": channel,
            }); return

        if path == "/api/service-visibility":
            _json_response(self, service_visibility_public_payload()); return

        if path == "/api/admin/service-visibility":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, service_visibility_admin_payload()); return

        if path == "/api/prices":
            _json_response(self, get_cached_prices_payload()); return

        if path == "/api/active-sale":
            _json_response(self, {"ok": True, "sale": get_active_sale()}); return

        if path == "/api/tg-config":
            _cards_list = _public_checkout_cards()
            _json_response(self, {
                "ok": True,
                "shop_tag": SHOP_TAG,
                "stars_rate": get_effective_stars_rate(),
                "stars_min": get_stars_min(),
                "stars_max": get_stars_max(),
                "payment_card": PAYMENT_CARD,
                "payment_cards": _cards_list,
                "premium_packs": get_effective_premium_packs(),
                "fragment_auto_price_enabled": fragment_auto_price_enabled(),
            }); return

        if path == "/api/tg/payment_options":
            _json_response(self, _tg_payment_options_payload()); return

        if path == "/api/reviews":
            id_col = _reviews_id_column()
            rows = db_query(f"SELECT {id_col}, user, text FROM reviews ORDER BY {id_col} DESC LIMIT 20")
            reviews = [{"id": r[0], "user": r[1], "text": r[2]} for r in rows]
            _json_response(self, {"ok": True, "reviews": reviews}); return

        if path == "/api/referral-stats":
            uid, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            cached_stats = get_user_read_cache(uid, "referral-stats")
            if cached_stats is not None:
                _json_response(self, cached_stats); return
            payload = growth_features.get_referral_stats(uid)
            set_user_read_cache(uid, "referral-stats", payload)
            _json_response(self, payload); return

        if path == "/api/admin/referral-summary":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, growth_features.get_referral_admin_summary()); return

        if path == "/api/admin/orders":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id, user, pack, player_id, chat_id, created_at, amount, player_nick, payment_bank, payment_card_label, receipt_url, receipt_id FROM orders WHERE status='pending' ORDER BY created_at DESC, id DESC")
            orders = [{"id": r[0], "user": f"@{r[1]}" if r[1] else str(r[4]), "pack": r[2],
                       "player_id": r[3], "chat_id": r[4], "created_at": (r[5] or "")[:16], "amount": r[6] or "?", "player_nick": r[7] or "", "payment_bank": r[8] or "",
                       "payment_card_label": r[9] or "", "receipt_url": r[10] or "", "receipt_id": r[11] or ""} for r in rows]
            orders = shop_plus.decorate_admin_orders(orders)
            orders = growth_features.attach_referral_payment_to_orders(orders)
            orders = _attach_crypto_payment_to_orders(orders)
            _json_response(self, {"ok": True, "orders": orders}); return

        if path == "/api/admin/search-orders":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            status_filter = (params.get("status") or "all").strip()
            q = (params.get("q") or "").strip().lower()
            limit_n = min(int(params.get("limit", 100)), 200)
            if status_filter == "all":
                base_rows = db_query(
                    "SELECT id, user, pack, player_id, chat_id, created_at, amount, player_nick, payment_bank, status, payment_card_label, receipt_url, receipt_id FROM orders ORDER BY created_at DESC, id DESC LIMIT 500"
                )
            else:
                base_rows = db_query(
                    "SELECT id, user, pack, player_id, chat_id, created_at, amount, player_nick, payment_bank, status, payment_card_label, receipt_url, receipt_id FROM orders WHERE status=? ORDER BY created_at DESC, id DESC LIMIT 500",
                    (status_filter,)
                )
            result = []
            for r in base_rows:
                oid, user, pack, pid, chat_id, cat, amt, pnick, pbank, status = r[:10]
                plabel = r[10] if len(r) > 10 else ""
                receipt_url = r[11] if len(r) > 11 else ""
                receipt_id = r[12] if len(r) > 12 else ""
                user_disp = f"@{user}" if user else str(chat_id or "")
                if q:
                    haystack = " ".join([
                        str(oid or ""), str(user or ""), str(pid or ""),
                        str(pnick or ""), str(pbank or ""), str(pack or ""),
                        str(chat_id or ""), str(amt or ""), str(receipt_url or "")
                    ]).lower()
                    if q not in haystack:
                        continue
                result.append({
                    "id": oid, "user": user_disp, "pack": pack,
                    "player_id": pid or "", "chat_id": chat_id,
                    "created_at": (cat or "")[:16], "amount": amt or "?",
                    "player_nick": pnick or "", "payment_bank": pbank or "",
                    "payment_card_label": plabel or "", "receipt_url": receipt_url or "",
                    "receipt_id": receipt_id or "",
                    "status": status
                })
                if len(result) >= limit_n:
                    break
            result = shop_plus.decorate_admin_orders(result)
            result = growth_features.attach_referral_payment_to_orders(result)
            result = _attach_crypto_payment_to_orders(result)
            _json_response(self, {"ok": True, "orders": result, "total": len(result)}); return

        if path == "/api/admin/stats":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, get_admin_stats_payload()); return

        if path == "/api/admin/action-log":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id, admin_id, action, detail, ts FROM admin_action_log ORDER BY id DESC LIMIT 100")
            logs = [{"id": r[0], "admin_id": r[1], "action": r[2], "detail": r[3], "ts": (r[4] or "")[:16]} for r in rows]
            _json_response(self, {"ok": True, "logs": logs}); return

        if path == "/api/admin/donations":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id, user_id, username, amount, method, status, created_at FROM donations ORDER BY id DESC LIMIT 50")
            donations = [{"id": r[0], "user_id": r[1], "user": f"@{r[2]}" if r[2] else str(r[1]),
                          "amount": r[3], "method": r[4], "status": r[5], "created_at": (r[6] or "")[:16]} for r in rows]
            _json_response(self, {"ok": True, "donations": donations}); return

        if path == "/api/admin/admins":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id FROM admins")
            admins = [{"id": r[0]} for r in rows]
            _json_response(self, {"ok": True, "admins": admins, "owner_id": MY_ID}); return

        if path == "/api/admin/promos":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT code, bonus_type, bonus_value, uses_left, total_uses, created_at, secret FROM promo_codes ORDER BY created_at DESC, code DESC")
            promos = [{"code": r[0], "bonus_type": r[1], "bonus_label": BONUS_TYPES.get(r[1], r[1]),
                       "bonus_value": r[2], "uses_left": r[3], "total_uses": r[4],
                       "created_at": (r[5] or "")[:16], "secret": bool(r[6])} for r in rows]
            _json_response(self, {"ok": True, "promos": promos, "bonus_types": BONUS_TYPES}); return

        if path == "/api/admin/prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, get_admin_prices_payload()); return

        if path == "/api/admin/tg-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            packs = []
            for p in PREMIUM_PACKS_BASE:
                v = get_setting(f"{p['id']}_price")
                price = int(v) if v and v.isdigit() else p["price"]
                packs.append({"id": p["id"], "label": p["label"], "price": price, "base": p["price"]})
            _json_response(self, {
                "ok": True,
                "stars_rate": get_stars_rate(),
                "stars_rate_default": STARS_RATE_DEFAULT,
                "stars_min": get_stars_min(),
                "stars_max": get_stars_max(),
                "premium_packs": packs
            }); return

        if path == "/api/admin/reviews":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            id_col = _reviews_id_column()
            rows = db_query(f"SELECT {id_col}, user, text FROM reviews ORDER BY {id_col} DESC LIMIT 30")
            reviews = [{"id": r[0], "user": r[1], "text": r[2]} for r in rows]
            _json_response(self, {"ok": True, "reviews": reviews}); return

        if path == "/api/admin/find":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            query = params.get("order_id", "").strip()
            if not query:
                _json_response(self, {"ok": False, "error": "Вкажи ID замовлення"}); return
            query_upper = query.upper()
            query_lower = query.lower().lstrip("@")
            sel = "SELECT id, user, pack, status, chat_id, player_id, created_at, amount, player_nick, payment_bank, receipt_url, receipt_id FROM orders"
            rows = (
                db_query(f"{sel} WHERE id=?", (query_upper,)) or
                db_query(f"{sel} WHERE player_id=?", (query,)) or
                db_query(f"{sel} WHERE LOWER(user)=?", (query_lower,)) or
                db_query(f"{sel} WHERE id LIKE ? OR player_id LIKE ? OR LOWER(user) LIKE ? ORDER BY created_at DESC, id DESC LIMIT 10",
                         (f"%{query_upper}%", f"%{query}%", f"%{query_lower}%"))
            )
            if not rows:
                _json_response(self, {"ok": False, "error": "Замовлення не знайдено"}); return
            orders = [{"id": r[0], "user": f"@{r[1]}" if r[1] else str(r[4]),
                       "pack": r[2], "status": r[3], "chat_id": r[4],
                       "player_id": r[5], "created_at": (r[6] or "")[:16], "amount": r[7] or "?", "player_nick": r[8] or "",
                       "payment_bank": (r[9] if len(r) > 9 else "") or "", "receipt_url": (r[10] if len(r) > 10 else "") or "",
                       "receipt_id": (r[11] if len(r) > 11 else "") or ""} for r in rows]
            orders = growth_features.attach_referral_payment_to_orders(orders)
            orders = _attach_crypto_payment_to_orders(orders)
            result = orders[0] if len(orders) == 1 else orders
            _json_response(self, {"ok": True, "order": result, "orders": orders, "count": len(orders)}); return

        if path == "/api/admin/pending-wheels":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id, user_id, username, created_at FROM pending_wheel_spins WHERE status='pending' ORDER BY id DESC")
            spins = [{"id": r[0], "user_id": r[1],
                      "user": f"@{r[2]}" if r[2] else str(r[1]),
                      "created_at": (r[3] or "")[:16]} for r in rows]
            _json_response(self, {"ok": True, "spins": spins, "prizes": PAID_WHEEL_PRIZES}); return

        if path == "/api/admin/wheel-history":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            rows = db_query("SELECT id, user_id, username, created_at, status, prize_id FROM pending_wheel_spins WHERE status != 'pending' ORDER BY id DESC LIMIT 50")
            prize_map = {p["id"]: p["name"] for p in PAID_WHEEL_PRIZES}
            history = [{"id": r[0], "user_id": r[1],
                        "user": f"@{r[2]}" if r[2] else str(r[1]),
                        "created_at": (r[3] or "")[:16],
                        "status": r[4],
                        "prize": prize_map.get(r[5] or "", r[5] or "—")} for r in rows]
            _json_response(self, {"ok": True, "history": history}); return

        if path == "/api/cart":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            purge_discontinued_tg_gifts_from_cart()
            cached_cart = get_user_read_cache(user_id, "cart")
            if cached_cart is not None:
                _json_response(self, cached_cart); return
            rows = db_query("SELECT id, pack, added_at FROM cart WHERE user_id=? ORDER BY id DESC", (user_id,))
            items = [
                {"id": r[0], "pack": r[1], "added_at": (r[2] or "")[:16]}
                for r in rows
                if is_sellable_cart_pack(r[1])
            ]
            progress = growth_features.cart_progress_for_user(user_id)
            clan = shop_plus.clan_discount_quote(len(items), progress.get("cart_total") or 0)
            payload = {"ok": True, "items": items, "progress": progress, "clan": clan}
            set_user_read_cache(user_id, "cart", payload)
            _json_response(self, payload); return

        if path == "/api/admin/carts":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            purge_discontinued_tg_gifts_from_cart()
            rows = db_query("SELECT id, user_id, pack, added_at FROM cart ORDER BY id DESC LIMIT 200")
            items = [
                {"id": r[0], "user_id": r[1], "pack": r[2], "added_at": (r[3] or "")[:16]}
                for r in rows
                if is_sellable_cart_pack(r[2])
            ]
            _json_response(self, {"ok": True, "items": items}); return

        if path == "/api/notifications":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            rows = db_query("SELECT id, type, message, created_at FROM notifications WHERE user_id=? AND read=0 ORDER BY id ASC LIMIT 20", (user_id,))
            notifs = [{"id": r[0], "type": r[1], "message": r[2], "created_at": r[3]} for r in rows]
            if notifs:
                ids = tuple(r[0] for r in rows[:20])
                placeholders = ",".join(["?"] * len(ids))
                db_exec(f"UPDATE notifications SET read=1 WHERE user_id=? AND id IN ({placeholders})", (user_id, *ids))
            _json_response(self, {"notifications": notifs}); return

        if path == "/api/ticket":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            rows = db_query("SELECT id, category, message, status, admin_reply, created_at, rating FROM tickets WHERE user_id=? ORDER BY created_at DESC LIMIT 20", (user_id,))
            tickets = [{"id": r[0], "category": r[1], "message": r[2], "status": r[3], "admin_reply": r[4], "created_at": r[5], "rating": r[6]} for r in rows]
            _json_response(self, {"tickets": tickets}); return

        if path == "/api/ticket/messages":
            ticket_id = int(params.get("ticket_id", 0) or 0)
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if not ticket_id:
                _json_response(self, {"ok": False, "messages": []}); return
            t = db_query_one("SELECT user_id, category, status, rating FROM tickets WHERE id=?", (ticket_id,))
            if not t or t[0] != user_id:
                _json_response(self, {"ok": False, "error": "Доступ заборонено"}); return
            msgs = db_query("SELECT sender, message, created_at FROM ticket_messages WHERE ticket_id=? ORDER BY id ASC", (ticket_id,))
            messages = [{"sender": r[0], "message": r[1], "created_at": (r[2] or "")[:16]} for r in msgs]
            _json_response(self, {"ok": True, "messages": messages, "ticket": {
                "category": t[1], "status": t[2], "rating": t[3]
            }}); return

        if path == "/api/admin/tickets":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            status_filter = params.get("status", "all")
            if status_filter == "all":
                rows = db_query("SELECT id, user_id, username, category, message, status, created_at, rating FROM tickets ORDER BY id DESC LIMIT 200")
            else:
                rows = db_query("SELECT id, user_id, username, category, message, status, created_at, rating FROM tickets WHERE status=? ORDER BY id DESC LIMIT 200", (status_filter,))
            tickets = [{"id": r[0], "user_id": r[1],
                        "user": f"@{r[2]}" if r[2] else str(r[1]),
                        "category": r[3], "message": r[4], "status": r[5],
                        "created_at": (r[6] or "")[:16], "rating": r[7]} for r in rows]
            tickets = shop_plus.decorate_admin_tickets(tickets)
            _json_response(self, {"ok": True, "tickets": tickets, "quick_replies": shop_plus.QUICK_REPLIES}); return

        if path == "/api/admin/ticket/messages":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            ticket_id = int(params.get("ticket_id", 0) or 0)
            if not ticket_id:
                _json_response(self, {"ok": False, "messages": []}); return
            ticket = db_query_one("SELECT user_id, username, category, status FROM tickets WHERE id=?", (ticket_id,))
            if not ticket:
                _json_response(self, {"ok": False, "error": "Тікет не знайдено"}); return
            msgs = db_query("SELECT sender, message, created_at FROM ticket_messages WHERE ticket_id=? ORDER BY id ASC", (ticket_id,))
            messages = [{"sender": r[0], "message": r[1], "created_at": (r[2] or "")[:16]} for r in msgs]
            _json_response(self, {"ok": True, "messages": messages, "ticket": {
                "user_id": ticket[0],
                "user": f"@{ticket[1]}" if ticket[1] else str(ticket[0]),
                "category": ticket[2], "status": ticket[3]
            }}); return

        if path == "/api/resolve-startapp":
            raw = (params.get("startapp") or params.get("start_param") or params.get("pack") or "").strip()
            _json_response(self, shop_plus.resolve_startapp_param(raw)); return

        if path == "/api/growth-settings":
            cached_settings = get_global_read_cache("growth-settings")
            if cached_settings is not None:
                _json_response(self, cached_settings); return
            settings = growth_features.growth_public_settings()
            settings.update(shop_plus.public_settings())
            payload = {"ok": True, "settings": settings}
            set_global_read_cache("growth-settings", payload)
            _json_response(self, payload); return

        if path == "/api/newyear":
            _json_response(self, {"ok": True, "newyear": customer_features.newyear_public_payload()}); return

        if path == "/api/faq":
            lang = (params.get("lang") or self.headers.get("X-App-Lang") or "uk").strip().lower()
            _json_response(self, {"ok": True, "items": customer_features.faq_items(lang), "manager_url": customer_features.manager_url()}); return

        if path == "/api/gift-certificates":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            stars_rate = get_effective_stars_rate()
            _json_response(self, {
                "ok": True,
                "catalog": gift_certificates.public_catalog(stars_rate),
                "balance_uah": gift_certificates.get_balance(user_id),
                "certificates": gift_certificates.list_for_buyer(user_id),
                "redeemed": gift_certificates.list_redeemed_by(user_id),
                "stars_rate": stars_rate,
            }); return

        if path == "/api/admin/gift-certificates":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, {"ok": True, "certificates": gift_certificates.admin_list()}); return

        if path == "/api/admin/newyear":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, {"ok": True, "newyear": customer_features.newyear_admin_payload()}); return

        if path == "/api/shop-plus":
            payload = shop_plus.public_settings()
            payload.update(shop_plus.catalog_public_payload())
            _json_response(self, {"ok": True, **payload}); return

        if path == "/api/leaderboard":
            user_id, _auth_err = _optional_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            cache_key = f"leaderboard:{int(user_id or 0)}"
            cached_board = get_global_read_cache(cache_key)
            if cached_board is not None:
                _json_response(self, cached_board); return
            payload = shop_plus.monthly_leaderboard(user_id)
            set_global_read_cache(cache_key, payload)
            _json_response(self, payload); return

        if path == "/api/channel-sub":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            _json_response(self, shop_plus.check_channel_subscription(user_id)); return

        if path == "/api/admin/utm-stats":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, shop_plus.utm_admin_stats()); return

        if path == "/api/admin/shop-plus":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            payload = shop_plus.public_settings()
            payload["utm"] = shop_plus.utm_admin_stats()
            _json_response(self, {"ok": True, **payload}); return

        if path == "/api/checkin":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            _json_response(self, growth_features.get_checkin_status(user_id)); return

        if path == "/api/admin/push/presets":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, {"ok": True, "presets": growth_features.list_presets()}); return

        if path == "/api/admin/push/audience":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            segment = str((params.get("segment") or "all")).strip() or "all"
            utm_source = str((params.get("utm") or params.get("utm_source") or "")).strip()
            _json_response(self, {
                "ok": True,
                "count": growth_features.audience_count(segment=segment, utm_source=utm_source),
                "segment": segment,
                "utm_source": utm_source,
                "segments": growth_features.list_audience_segments(),
            }); return

        if path == "/api/admin/push/history":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, {
                "ok": True,
                "history": growth_features.list_broadcast_history(),
                "status": growth_features.get_broadcast_status(),
            }); return

        if path == "/api/admin/auto-pricing":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, growth_features.get_auto_pricing_config()); return

        if path == "/api/admin/growth-settings":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            settings = growth_features.growth_public_settings()
            settings.update(shop_plus.public_settings())
            _json_response(self, {"ok": True, "settings": settings}); return

        if path == "/api/live-feed":
            if not _rl_allow(f"livefeed:{ip}", 30, 60):
                _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте."}, 429); return
            _json_response(self, growth_features.get_live_feed()); return

        if path == "/api/uc-bundle":
            target = _parse_int(params.get("target") or params.get("uc"), 0) or 0
            _json_response(self, growth_features.solve_uc_bundle(target)); return

        if path == "/api/saved-players":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            cached_players = get_user_read_cache(user_id, "saved-players")
            if cached_players is not None:
                _json_response(self, cached_players); return
            payload = growth_features.list_saved_players(user_id)
            set_user_read_cache(user_id, "saved-players", payload)
            _json_response(self, payload); return

        if path == "/api/price-alerts":
            user_id, _auth_err = _require_webapp_user(self, params=params)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            cached_alerts = get_user_read_cache(user_id, "price-alerts")
            if cached_alerts is not None:
                _json_response(self, cached_alerts); return
            payload = growth_features.list_price_alerts(user_id)
            set_user_read_cache(user_id, "price-alerts", payload)
            _json_response(self, payload); return

        if path == "/api/admin/price-alerts":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _json_response(self, growth_features.price_alert_counts()); return

        if path.startswith("/api/"):
            _json_response(self, {"ok": False, "error": "Невідомий метод API"}, 404); return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        try:
            self._do_POST_inner()
        except Exception as _ex:
            logging.error(f"do_POST unhandled: {_ex}", exc_info=True)
            try: _json_response(self, {"ok": False, "error": "Внутрішня помилка сервера"}, 500)
            except Exception: pass

    def _handle_upload_receipt_multipart(self, body, content_type, ip):
        fields, files = _parse_multipart_body(body, content_type)
        data = dict(fields)
        user_id, _auth_err = _require_webapp_user(self, data=data)
        if _auth_err:
            _reject_user_auth(self, _auth_err); return
        if user_id and not _rl_allow(f"receipt:{user_id}", 10, 60):
            _json_response(self, {"ok": False, "error": "Забагато завантажень. Зачекайте хвилину."}, 429); return
        fileinfo = files.get("receipt_image") or files.get("file") or files.get("image")
        if not fileinfo:
            _json_response(self, {"ok": False, "error": "Додайте скріншот квитанції"}, 400); return
        image_bytes, mime, err = _decode_receipt_image_bytes(fileinfo.get("data") or b"", fileinfo.get("content_type") or "")
        if err:
            _json_response(self, {"ok": False, "error": err}, 400); return
        receipt_id = _store_receipt(user_id, image_bytes, mime)
        _json_response(self, {"ok": True, "receipt_id": receipt_id, "mime": mime}); return

    def _do_POST_inner(self):
        path = self.path.split("?")[0]
        ip = _get_client_ip(self)
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            _json_response(self, {"ok": False, "error": "Bad Content-Length"}, 400); return
        if length < 0:
            _json_response(self, {"ok": False, "error": "Bad Content-Length"}, 400); return
        if path == "/api/upload-receipt":
            max_bytes = MAX_RECEIPT_POST_BYTES
        elif path == "/api/admin/channel-post":
            max_bytes = MAX_CHANNEL_POST_BYTES
        else:
            max_bytes = MAX_POST_BYTES
        if length > max_bytes:
            _json_response(self, {"ok": False, "error": "Request too large"}, 413); return
        body = self.rfile.read(min(length, max_bytes))
        content_type = str(self.headers.get("Content-Type") or "")

        if _ip_is_blocked(ip):
            _json_response(self, {"ok": False, "error": "Доступ заборонено."}, 403); return
        if not _rl_allow(f"ip:{ip}", 120, 60):
            _ip_violation(ip, path, "IP rate limit exceeded")
            _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте."}, 429); return

        if path == "/api/upload-receipt" and "multipart/form-data" in content_type.lower():
            self._handle_upload_receipt_multipart(body, content_type, ip)
            return

        try:
            data = json.loads(body)
        except Exception:
            _json_response(self, {"ok": False, "error": "Bad JSON"}, 400); return

        if path == "/api/user/language":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            lang = str(data.get("lang") or "").strip().lower()
            if not i18n.is_supported_lang(lang):
                _json_response(self, {"ok": False, "error": "invalid language"}, 400); return
            saved = i18n.set_user_lang(user_id, lang)
            _json_response(self, {"ok": True, "lang": saved}); return

        if path == "/api/gift-certificates/buy":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"giftbuy:{user_id}", 5, 60):
                _json_response(self, {"ok": False, "error": "Забагато замовлень. Зачекайте хвилину."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            created, err = _create_gift_cert_order(user_id, username, data)
            if err:
                _json_response(self, {"ok": False, "error": err}, 400); return
            try:
                _notify_admin_order(
                    created["order_id"], created["pack"], str(user_id), created["amount_uah"], user_id, username,
                    payment_bank=created.get("payment_bank") or None,
                )
            except Exception as notify_exc:
                logging.warning("gift cert admin notify failed: %s", notify_exc)
            if created.get("payment_method") == "stars":
                link, payload = _gift_stars_invoice_link(user_id, created["order_id"], created["amount_uah"], created["stars"])
                created["invoice_link"] = link
                created["invoice_payload"] = payload
            invalidate_user_read_cache(user_id)
            _json_response(self, created); return

        if path == "/api/gift-certificates/redeem":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if not _rl_allow(f"giftredeem-ip:{ip}", 10, 60):
                _json_response(self, {"ok": False, "error": "Забагато спроб. Зачекайте хвилину."}, 429); return
            if user_id and not _rl_allow(f"giftredeem:{user_id}", 8, 60):
                _json_response(self, {"ok": False, "error": "Забагато спроб. Зачекайте хвилину."}, 429); return
            code = _sanitize(str(data.get("code") or ""), 32)
            result = gift_certificates.redeem(user_id, code)
            status = 200 if result.get("ok") else (429 if result.get("paused") else 400)
            _json_response(self, result, status); return

        if path == "/api/admin/gift-certificates/disable":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = gift_certificates.admin_disable(data.get("code"))
            if result.get("ok"):
                try:
                    disabled_code = gift_certificates.normalize_code(data.get("code"))
                    log_admin_action(0, "GIFT_CERT_DISABLE", f"code_tail={disabled_code[-4:] if disabled_code else ''}")
                except Exception:
                    pass
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/check-admin":
            init_data = _init_data_from_request(self, data)
            result = validate_telegram_init_data(init_data, TOKEN)
            if not result.get("ok"):
                _json_response(self, {"ok": False, "is_admin": False, "error": result.get("error") or "invalid initData"}); return
            user_id = int(result["user_id"])
            claimed = claimed_user_id(data=data)
            if not user_id_matches_init_data(user_id, claimed):
                _json_response(self, {"ok": False, "is_admin": False, "error": "user_id mismatch"}); return
            admin_row = db_query_one("SELECT id FROM admins WHERE id=?", (user_id,))
            _json_response(self, {"ok": True, "is_admin": bool(admin_row) or is_admin(user_id), "user_id": user_id}); return

        if path == "/api/resolve-user":
            init_data = _init_data_from_request(self, data)
            result = validate_telegram_init_data(init_data, TOKEN)
            if not result.get("ok"):
                _ip_violation(ip, path, result.get("error") or "invalid initData")
                _json_response(self, {"ok": False, "error": result.get("error") or "invalid initData"}); return
            user_id = int(result["user_id"])
            claimed = claimed_user_id(data=data)
            if not user_id_matches_init_data(user_id, claimed):
                _json_response(self, {"ok": False, "error": "user_id mismatch"}); return
            user_obj = result.get("user") or {}
            uname_real = str(user_obj.get("username") or "").strip()
            uname_val = uname_real or user_obj.get("first_name") or ""
            update_user_profile(user_id, username=uname_real or None)
            _json_response(self, {"ok": True, "user_id": user_id, "username": uname_val}); return

        if path == "/api/track-visit":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id:
                if _rl_allow(f"visit:{user_id}", 5, 60):
                    update_user_profile(user_id, username=_username_from_webapp_request(self, data) or None)
                    threading.Thread(target=check_achievements, args=(user_id,), daemon=True).start()
            _json_response(self, {"ok": True}); return

        if path == "/api/upload-receipt":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"receipt:{user_id}", 10, 60):
                _json_response(self, {"ok": False, "error": "Забагато завантажень. Зачекайте хвилину."}, 429); return
            image_bytes, mime, err = _decode_receipt_image_payload(data.get("receipt_image") or data.get("image"), data.get("receipt_mime") or data.get("mime") or "")
            if err:
                _json_response(self, {"ok": False, "error": err}, 400); return
            if not image_bytes:
                _json_response(self, {"ok": False, "error": "Додайте скріншот квитанції"}, 400); return
            receipt_id = _store_receipt(user_id, image_bytes, mime)
            _json_response(self, {"ok": True, "receipt_id": receipt_id, "mime": mime}); return

        if path == "/api/admin/service-visibility":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            _ok_vis, _err_vis = update_service_visibility(data)
            if not _ok_vis:
                _json_response(self, {"ok": False, "error": _err_vis}, 400); return
            payload = service_visibility_admin_payload()
            payload["message"] = "Видимість послуг збережено"
            _json_response(self, payload); return

        if path == "/api/submit-order":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"order:{user_id}", 5, 60):
                _json_response(self, {"ok": False, "error": "Забагато замовлень. Зачекайте хвилину."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            pack = str(data.get("pack", ""))
            is_gift = bool(data.get("is_gift"))
            gift_note = _sanitize(str(data.get("gift_note", "") or ""), growth_features.GIFT_NOTE_MAX).strip()
            recipient_id = _sanitize(str(data.get("recipient_player_id", "") or ""), 32).strip()
            player_id = _sanitize(str(data.get("player_id", "")), 32).strip()
            if is_gift and recipient_id:
                player_id = recipient_id
            player_nick = _sanitize(str(data.get("player_nick", "")).strip(), 64)
            payment_bank = _sanitize(str(data.get("payment_bank", "") or ""), 64).strip()
            base_amount = int(data.get("amount", 0))
            flash_order = bool(data.get("flash_order", False))
            mix_packs = data.get("mix_packs", None)
            if shop_plus.is_vip_pack(pack):
                player_id = str(user_id)
                player_nick = player_nick or "VIP"
            if not pack or not player_id:
                _json_response(self, {"ok": False, "error": "Відсутні дані"}); return
            if is_discontinued_tg_gift(pack):
                _json_response(self, {"ok": False, "error": DISCONTINUED_TG_GIFT_ERROR}, 400); return
            _hidden_packs = list(mix_packs) if isinstance(mix_packs, list) else [pack]
            if hidden_service_for_packs(_hidden_packs) or hidden_service_for_packs([pack]):
                _json_response(self, {"ok": False, "error": SERVICE_UNAVAILABLE_MSG, "service_hidden": True}, 403); return
            if not shop_plus.is_vip_pack(pack) and not _valid_player_id(player_id):
                _ip_violation(ip, path, f"invalid player_id={player_id[:32]}")
                _json_response(self, {"ok": False, "error": "Ігровий ID повинен містити від 5 до 16 цифр"}); return
            if is_gift and len(gift_note) > growth_features.GIFT_NOTE_MAX:
                _json_response(self, {"ok": False, "error": "Текст подарунка задовгий"}); return
            vip_pct = 0
            stacked_pct = 0
            consumed_bonus_id = None
            consumed_ref = 0
            packs, pack_err = _checkout_packs_from_request(pack, mix_packs)
            if pack_err:
                if mix_packs is not None and pack_err != "Невірний мікс":
                    _json_response(self, {"ok": False, "error": pack_err}, 400); return
                _json_response(self, {"ok": False, "error": pack_err}); return
            checkout_pack = packs[0]
            if mix_packs is not None:
                pack = _canonical_mix_pack_name(packs)
            resolved = resolve_checkout_discount_choice(user_id, checkout_pack, data)
            if not resolved.get("ok"):
                _json_response(self, {"ok": False, "error": resolved.get("error") or "Невірний вибір знижки"}, 400); return
            disc_pct = int(resolved.get("disc_pct") or 0)
            disc_src = resolved.get("disc_src")
            disc_id = resolved.get("disc_id")
            apply_vip = bool(resolved.get("apply_vip"))
            quote = _quote_checkout_selection(user_id, packs, disc_pct, apply_vip)
            if not quote.get("ok", True):
                _json_response(self, {"ok": False, "error": quote.get("error") or "Невірний мікс"}, 400); return
            true_sum = int(quote.get("final_price") or 0)
            if mix_packs is not None and true_sum != base_amount:
                _json_response(self, {"ok": False, "error": f"Невірна сума. Очікується {true_sum} грн"}); return
            final_price = true_sum
            vip_pct = int(quote.get("vip_pct") or 0)
            stacked_pct = int(quote.get("discount_pct") or 0)
            if resolved.get("consume"):
                consumed_ok, consumed_bonus_id, consumed_ref = _consume_checkout_discount(disc_pct, disc_src, disc_id)
            else:
                consumed_ok, consumed_bonus_id, consumed_ref = True, None, 0
            if not consumed_ok:
                _json_response(self, {"ok": False, "error": "Знижку вже використано. Оновіть сторінку і спробуйте ще раз."}, 409); return
            total_discount = int(stacked_pct or 0) or shop_plus.stacked_discount_pct(vip_pct, disc_pct)
            points_to_spend = 0 if shop_plus.is_vip_pack(pack) else data.get("points_to_spend", 0)
            points_quote = growth_features.apply_points_discount(user_id, final_price, points_to_spend)
            if points_quote.get("ok") is False:
                _restore_checkout_discount(user_id, consumed_bonus_id, consumed_ref)
                _json_response(self, {"ok": False, "error": points_quote.get("error") or "Недостатньо балів"}, 409); return
            if points_quote.get("discount_uah"):
                final_price = points_quote["final_price"]
            order_id = str(uuid.uuid4()).replace("-", "")[:12].upper()
            original_price = final_price
            gift_pay, gift_err = _apply_gift_checkout(user_id, order_id, final_price, data, pack=pack)
            if gift_err:
                _restore_checkout_discount(user_id, consumed_bonus_id, consumed_ref)
                pts_used = int(points_quote.get("points_used") or 0)
                if pts_used > 0:
                    add_points(user_id, pts_used, f"Повернення балів: подарункова оплата не вдалася", notify=False)
                _json_response(self, {"ok": False, "error": gift_err}, 409); return
            final_price = gift_pay["payable_uah"]
            referral_pay, referral_err = _apply_referral_checkout(user_id, order_id, final_price, data)
            if referral_err:
                _refund_gift_hold(order_id)
                _restore_checkout_discount(user_id, consumed_bonus_id, consumed_ref)
                pts_used = int(points_quote.get("points_used") or 0)
                if pts_used > 0:
                    add_points(user_id, pts_used, f"Повернення балів: реферальна оплата не вдалася", notify=False)
                _json_response(self, {"ok": False, "error": referral_err}, 409); return
            final_price = referral_pay["payable_uah"]
            if gift_pay.get("fully_covered"):
                pay_info = _gift_covered_payment()
            elif referral_pay.get("fully_covered"):
                pay_info = _referral_covered_payment()
            else:
                pay_info, pay_err = _resolve_order_payment(data, user_id)
                if pay_err:
                    growth_features.refund_referral_for_order(order_id)
                    _refund_gift_hold(order_id)
                    _restore_checkout_discount(user_id, consumed_bonus_id, consumed_ref)
                    pts_used = int(points_quote.get("points_used") or 0)
                    if pts_used > 0:
                        add_points(user_id, pts_used, f"Повернення балів: оплата не підтверджена", notify=False)
                    _json_response(self, {"ok": False, "error": pay_err}, 400); return
            payment_bank = pay_info.get("payment_bank") or payment_bank
            try:
                db_exec(
                    "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, player_nick, payment_bank, bonus_id, ref_discount_used, points_used, refunded, payment_card_id, payment_card_label, receipt_url, receipt_id, referral_paid_uah, original_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order_id, username, pack, "pending", user_id, player_id, created_at_now(), _store_order_amount(final_price), player_nick or None, payment_bank or None, consumed_bonus_id, 1 if consumed_ref == 1 else 0, int(points_quote.get("points_used") or 0), 0, pay_info.get("payment_card_id") or None, pay_info.get("payment_card_label") or None, pay_info.get("receipt_url") or None, pay_info.get("receipt_id") or None, referral_pay.get("applied_uah") or 0, original_price)
                )
                _persist_gift_paid(order_id, gift_pay, pay_info)
                if consumed_ref == 2:
                    db_exec("UPDATE orders SET review_discount_used=1 WHERE id=?", (order_id,))
            except Exception:
                growth_features.refund_referral_for_order(order_id)
                _refund_gift_hold(order_id)
                _restore_checkout_discount(user_id, consumed_bonus_id, consumed_ref)
                pts_used = int(points_quote.get("points_used") or 0)
                if pts_used > 0:
                    add_points(user_id, pts_used, "Повернення балів: замовлення не збережено", notify=False)
                raise
            try:
                if is_gift:
                    growth_features.save_order_gift(order_id, gift_note)
                buyer_pid = _sanitize(str(data.get("buyer_player_id", "") or ""), 32).strip()
                if not shop_plus.is_vip_pack(pack):
                    growth_features.autosave_player_id(
                        user_id,
                        buyer_pid if is_gift and buyer_pid else player_id,
                        is_gift=is_gift and not buyer_pid,
                    )
            except Exception as gift_exc:
                logging.warning(f"order extras save failed: {gift_exc}")
            _notify_admin_order(order_id, pack, player_id, final_price, user_id, username,
                               mix_packs_list=mix_packs if mix_packs is not None else None,
                               player_nick=player_nick or None,
                               payment_bank=payment_bank or None,
                               receipt_url=pay_info.get("receipt_url") or None,
                               receipt_bytes=pay_info.get("image_bytes"),
                               receipt_mime=pay_info.get("image_mime"),
                               payment_card_label=pay_info.get("payment_card_label") or None)
            update_user_profile(user_id, username=username or None)
            if flash_order:
                grant_achievement(user_id, "flash")
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "order_id": order_id, "final_price": final_price,
                                  "discount": total_discount, "vip_pct": vip_pct,
                                  "promo_discount": disc_pct, "points_used": points_quote.get("points_used", 0),
                                  "points_discount_uah": points_quote.get("discount_uah", 0),
                                  "referral_paid_uah": referral_pay.get("applied_uah") or 0,
                                  "gift_paid_uah": gift_pay.get("applied_uah") or 0,
                                  "original_amount": original_price,
                                  "fully_covered_by_referral": bool(referral_pay.get("fully_covered")),
                                  "fully_covered_by_gift": bool(gift_pay.get("fully_covered"))}); return

        if path == "/api/submit-tg-order":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"tgorder:{user_id}", 5, 60):
                _json_response(self, {"ok": False, "error": "Забагато замовлень. Зачекайте хвилину."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            pack = _sanitize(str(data.get("pack", "")), 128)
            tg_tag = _sanitize(str(data.get("tg_tag", "")), 64).strip()
            tg_payment_bank = _sanitize(str(data.get("payment_bank", "") or ""), 64).strip()
            if not pack or not tg_tag:
                _json_response(self, {"ok": False, "error": "Відсутні дані"}, 400); return
            if len(tg_tag) < 3:
                _json_response(self, {"ok": False, "error": "Введіть правильний Telegram тег"}, 400); return
            payment_method_raw = str(data.get("payment_method") or "").strip().lower()
            if payment_method_raw and payment_method_raw not in ("card", "crypto_gram", "crypto_usdt_ton", "gram", "usdt_ton", "usdt"):
                _json_response(self, {"ok": False, "error": "Невідомий спосіб оплати"}, 400); return
            resolved = resolve_tg_order_price(pack)
            if not resolved.get("ok"):
                _json_response(self, {"ok": False, "error": resolved.get("error") or "Невідомий пакет"}, 400); return
            if _reject_hidden_service(self, "tg_premium" if resolved.get("kind") == "premium" else "tg_stars"):
                return
            pack = resolved.get("pack") or pack
            amount = int(resolved["amount"])
            tg_review_discount_used = 0
            tg_discounted, tg_has_review_disc = review_discount_tg_price(user_id, amount)
            if tg_has_review_disc and consume_review_discount(user_id):
                amount = tg_discounted
                tg_review_discount_used = 1
            order_id = str(uuid.uuid4()).replace("-", "")[:12].upper()
            original_amount = amount
            gift_pay, gift_err = _apply_gift_checkout(user_id, order_id, amount, data, pack=pack)
            if gift_err:
                if tg_review_discount_used:
                    restore_review_discount(user_id)
                _json_response(self, {"ok": False, "error": gift_err}, 409); return
            amount = gift_pay["payable_uah"]
            referral_pay, referral_err = _apply_referral_checkout(user_id, order_id, amount, data)
            if referral_err:
                _refund_gift_hold(order_id)
                if tg_review_discount_used:
                    restore_review_discount(user_id)
                _json_response(self, {"ok": False, "error": referral_err}, 409); return
            amount = referral_pay["payable_uah"]
            covered = bool(gift_pay.get("fully_covered") or referral_pay.get("fully_covered"))
            if gift_pay.get("fully_covered"):
                pay_info = _gift_covered_payment()
            elif referral_pay.get("fully_covered"):
                pay_info = _referral_covered_payment()
            elif _crypto_method_code(data):
                pay_info, pay_err = _resolve_tg_crypto_payment(data, user_id, resolved, amount, original_amount)
                if pay_err:
                    growth_features.refund_referral_for_order(order_id)
                    _refund_gift_hold(order_id)
                    if tg_review_discount_used:
                        restore_review_discount(user_id)
                    _json_response(self, {"ok": False, "error": pay_err}, 400); return
            else:
                pay_info, pay_err = _resolve_order_payment(data, user_id)
                if pay_err:
                    growth_features.refund_referral_for_order(order_id)
                    _refund_gift_hold(order_id)
                    if tg_review_discount_used:
                        restore_review_discount(user_id)
                    _json_response(self, {"ok": False, "error": pay_err}, 400); return
            tg_payment_bank = pay_info.get("payment_bank") or tg_payment_bank
            if str(pay_info.get("payment_method") or "").startswith("crypto_") and not covered:
                # Unique per-order comment: the buyer puts the order id into the transfer comment.
                pay_info["crypto_memo"] = order_id
            try:
                db_exec(
                    "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_bank, payment_card_id, payment_card_label, receipt_url, receipt_id, referral_paid_uah, original_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order_id, username, pack, "pending", user_id, tg_tag, created_at_now(), _store_order_amount(amount), tg_payment_bank or None, pay_info.get("payment_card_id") or None, pay_info.get("payment_card_label") or None, pay_info.get("receipt_url") or None, pay_info.get("receipt_id") or None, referral_pay.get("applied_uah") or 0, original_amount)
                )
                _persist_order_crypto_fields(order_id, pay_info)
                _persist_gift_paid(order_id, gift_pay, pay_info)
                if tg_review_discount_used:
                    db_exec("UPDATE orders SET review_discount_used=1 WHERE id=?", (order_id,))
            except Exception:
                growth_features.refund_referral_for_order(order_id)
                _refund_gift_hold(order_id)
                if tg_review_discount_used:
                    restore_review_discount(user_id)
                raise
            try:
                user_label_str = f"@{username}" if username else str(user_id)
                crypto_paid = str(pay_info.get("payment_method") or "").startswith("crypto_")
                if crypto_paid:
                    bank_line_tg = f"\n{pay_info.get('payment_card_label') or tg_payment_bank}"
                    if pay_info.get("crypto_wallet_address"):
                        bank_line_tg += f"\n📬 Гаманець: {pay_info.get('crypto_wallet_address')}"
                    if pay_info.get("crypto_memo"):
                        bank_line_tg += f"\n📝 Memo: {pay_info.get('crypto_memo')}"
                    if pay_info.get("crypto_tx_hash"):
                        bank_line_tg += f"\n🔗 TX: {pay_info.get('crypto_tx_hash')}"
                    bank_line_tg += "\n🌐 Мережа: TON"
                else:
                    bank_line_tg = f"\n🏦 Банк: {tg_payment_bank}" if tg_payment_bank else ""
                receipt_line_tg = f"\n📎 Квитанція: {pay_info.get('receipt_url')}" if pay_info.get("receipt_url") else ""
                referral_line_tg = ""
                if float(referral_pay.get("applied_uah") or 0) > 0:
                    pay_word = "криптою" if crypto_paid else "карткою"
                    referral_line_tg = (
                        f"\n👥 Реферальний баланс: −{float(referral_pay.get('applied_uah') or 0):.2f} грн"
                        f"\n💵 До сплати {pay_word}: {amount} грн (було {original_amount} грн)"
                    )
                    if float(amount or 0) <= 0:
                        referral_line_tg += "\n✅ Повністю оплачено реферальним балансом"
                text = (f"⭐ ТГ ЗАМОВЛЕННЯ!\n🆔 {order_id}\n👤 {user_label_str}\n🎁 {pack}\n📲 Тег: {tg_tag}\n💵 Сума: {amount} грн{referral_line_tg}{bank_line_tg}{receipt_line_tg}")
                ok_btn = json.dumps({"inline_keyboard": [[
                    {"text": "✅ Готово", "callback_data": f"ok_{order_id}"},
                    {"text": "❌ Відхилити", "callback_data": f"no_{order_id}"}
                ]]})
                if pay_info.get("image_bytes"):
                    mime = pay_info.get("image_mime") or "image/jpeg"
                    if len(text) <= 1024:
                        if not _try_send_admin_receipt(MY_ID, text, ok_btn, pay_info.get("image_bytes"), mime):
                            fallback = text + "\n⚠️ Не вдалося прикріпити скрін квитанції"
                            _tg_api_request("sendMessage", fields={"chat_id": str(MY_ID), "text": fallback, "reply_markup": ok_btn})
                    else:
                        attached = _try_send_admin_receipt(
                            MY_ID, f"📎 Квитанція до замовлення {order_id}", None, pay_info.get("image_bytes"), mime
                        )
                        msg = text if attached else (text + "\n⚠️ Не вдалося прикріпити скрін квитанції")
                        _tg_api_request("sendMessage", fields={"chat_id": str(MY_ID), "text": msg, "reply_markup": ok_btn})
                else:
                    params = urllib.parse.urlencode({"chat_id": MY_ID, "text": text, "reply_markup": ok_btn}).encode()
                    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=params)
                    urllib.request.urlopen(req, timeout=5)
            except Exception as e:
                logging.warning(f"TG order admin notify error: {e}")
            if gift_pay.get("fully_covered") or referral_pay.get("fully_covered"):
                fragment_delivery.maybe_schedule_for_paid_order(order_id)
            update_user_profile(user_id, username=username or None)
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "order_id": order_id, "amount": amount, "final_price": amount,
                                  "referral_paid_uah": referral_pay.get("applied_uah") or 0,
                                  "gift_paid_uah": gift_pay.get("applied_uah") or 0,
                                  "original_amount": original_amount,
                                  "fully_covered_by_referral": bool(referral_pay.get("fully_covered")),
                                  "fully_covered_by_gift": bool(gift_pay.get("fully_covered")),
                                  "crypto_payment": ({
                                      "currency": pay_info.get("crypto_currency") or "",
                                      "amount": pay_info.get("crypto_amount") or "",
                                      "wallet_address": pay_info.get("crypto_wallet_address") or "",
                                      "memo": pay_info.get("crypto_memo") or "",
                                      "payment_method": pay_info.get("payment_method") or "",
                                  } if str(pay_info.get("payment_method") or "").startswith("crypto_") and not covered else None),
                                  "review_discount_used": bool(tg_review_discount_used),
                                  "review_discount_pct": REVIEW_DISCOUNT_PCT if tg_review_discount_used else 0}); return

        if path == "/api/cart/add":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"cart:{user_id}", 20, 60):
                _json_response(self, {"ok": False, "error": "Забагато дій з кошиком."}, 429); return
            pack = str(data.get("pack", ""))
            if not user_id or not pack:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            if is_discontinued_tg_gift(pack) or pack not in ALL_PACKS:
                _json_response(self, {"ok": False, "error": DISCONTINUED_TG_GIFT_ERROR if is_discontinued_tg_gift(pack) else "Пак не знайдено"}); return
            if hidden_service_for_packs([pack]):
                _json_response(self, {"ok": False, "error": SERVICE_UNAVAILABLE_MSG, "service_hidden": True}, 403); return
            purge_discontinued_tg_gifts_from_cart()
            if sellable_cart_count(user_id) >= 20:
                _json_response(self, {"ok": False, "error": "Кошик переповнений (макс. 20 позицій)"}); return
            existing = db_query_one("SELECT id FROM cart WHERE user_id=? AND pack=?", (user_id, pack))
            if existing:
                _json_response(self, {"ok": False, "error": "Вже є в кошику"}); return
            db_exec("INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)", (user_id, pack, created_at_now()))
            invalidate_user_read_cache(user_id, "cart", "profile")
            _json_response(self, {"ok": True, "message": "Додано до кошика"}); return

        if path == "/api/cart/add-many":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"cart:{user_id}", 20, 60):
                _json_response(self, {"ok": False, "error": "Забагато дій з кошиком."}, 429); return
            packs = data.get("packs") or data.get("items") or []
            if not isinstance(packs, list) or not packs:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            added = 0
            skipped = 0
            purge_discontinued_tg_gifts_from_cart()
            for pack in packs:
                pack = str(pack or "")
                if is_discontinued_tg_gift(pack) or pack not in ALL_PACKS:
                    skipped += 1
                    continue
                if hidden_service_for_packs([pack]):
                    skipped += 1
                    continue
                if sellable_cart_count(user_id) >= 20:
                    skipped += 1
                    continue
                db_exec("INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)", (user_id, pack, created_at_now()))
                added += 1
            invalidate_user_read_cache(user_id, "cart", "profile")
            _json_response(self, {"ok": True, "added": added, "skipped": skipped, "message": "Додано до кошика"}); return

        if path == "/api/cart/remove":
            item_id = int(data.get("id", 0))
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            db_exec("DELETE FROM cart WHERE id=? AND user_id=?", (item_id, user_id))
            invalidate_user_read_cache(user_id, "cart", "profile")
            _json_response(self, {"ok": True}); return

        if path == "/api/ticket":
            if _reject_hidden_service(self, "support"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"ticket:{user_id}", 3, 300):
                _json_response(self, {"ok": False, "error": "Забагато тікетів. Зачекайте 5 хвилин."}, 429); return
            category = str(data.get("category", "")).strip()[:64]
            message = str(data.get("message", "")).strip()
            username = str(data.get("username", "")).strip()[:64]
            if not user_id or not category or not message:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            if len(message) > 1000:
                _json_response(self, {"ok": False, "error": "Повідомлення занадто довге (макс 1000 символів)"}); return
            open_count = db_query_one("SELECT COUNT(*) FROM tickets WHERE user_id=? AND status='open'", (user_id,))
            if open_count and open_count[0] >= 5:
                _json_response(self, {"ok": False, "error": "Забагато відкритих тікетів. Зачекайте відповіді адміна."}); return
            cur = db_exec("INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
                          (user_id, user_id, username, category, message, "open", created_at_now()))
            tid = cur.lastrowid
            db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                    (tid, "user", message, created_at_now()))
            _notify_admin_ticket(tid, user_id, username, category, message)
            _json_response(self, {"ok": True, "ticket_id": tid}); return

        if path == "/api/ticket/reply":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}); return
            ticket_id = int(data.get("ticket_id", 0))
            reply = str(data.get("reply", "")).strip()
            if not ticket_id or not reply:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            ticket = db_query_one("SELECT user_id, category FROM tickets WHERE id=?", (ticket_id,))
            if not ticket:
                _json_response(self, {"ok": False, "error": "Тікет не знайдено"}); return
            db_exec("UPDATE tickets SET admin_reply=?, status='answered', replied_at=? WHERE id=?", (reply, created_at_now(), ticket_id))
            db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                    (ticket_id, "admin", reply, created_at_now()))
            push_notification(ticket[0], "ticket_reply", f"🎫 Відповідь на тікет #{ticket_id} [{ticket[1]}]: {reply[:80]}")
            try:
                msg_txt = f"🎫 Відповідь по тікету #{ticket_id} [{ticket[1]}]:\n\n{reply}"
                p = urllib.parse.urlencode({"chat_id": ticket[0], "text": msg_txt}).encode()
                urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=p), timeout=5)
            except Exception as e:
                logging.warning(f"ticket reply send error: {e}")
            _json_response(self, {"ok": True}); return

        if path == "/api/admin/ticket/status":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            ticket_id = int(data.get("ticket_id", 0))
            status = str(data.get("status", "")).strip()
            valid_statuses = ("open", "waiting", "closed", "answered")
            if not ticket_id or status not in valid_statuses:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            ticket = db_query_one("SELECT user_id FROM tickets WHERE id=?", (ticket_id,))
            if not ticket:
                _json_response(self, {"ok": False, "error": "Тікет не знайдено"}); return
            db_exec("UPDATE tickets SET status=? WHERE id=?", (status, ticket_id))
            if status == "closed":
                push_notification(ticket[0], "ticket_closed", f"⬜ Тікет #{ticket_id} закрито адміном. Оцініть будь ласка підтримку!")
            _json_response(self, {"ok": True}); return

        if path == "/api/admin/ticket/message":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            ticket_id = int(data.get("ticket_id", 0))
            message = str(data.get("message", "")).strip()
            if not ticket_id or not message:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            ticket = db_query_one("SELECT user_id, category FROM tickets WHERE id=?", (ticket_id,))
            if not ticket:
                _json_response(self, {"ok": False, "error": "Тікет не знайдено"}); return
            db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                    (ticket_id, "admin", message, created_at_now()))
            db_exec("UPDATE tickets SET status='answered', admin_reply=?, replied_at=? WHERE id=?",
                    (message, created_at_now(), ticket_id))
            push_notification(ticket[0], "ticket_reply", f"🎫 Відповідь на тікет #{ticket_id} [{ticket[1]}]: {message[:80]}")
            try:
                msg_txt = f"🎫 Відповідь по тікету #{ticket_id} [{ticket[1]}]:\n\n{message}"
                p = urllib.parse.urlencode({"chat_id": ticket[0], "text": msg_txt}).encode()
                urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=p), timeout=5)
            except Exception as e:
                logging.warning(f"ticket admin msg send error: {e}")
            _json_response(self, {"ok": True}); return

        if path == "/api/ticket/close":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            ticket_id = int(data.get("ticket_id", 0))
            rating = int(data.get("rating", 0) or 0)
            if not user_id or not ticket_id:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            ticket = db_query_one("SELECT user_id FROM tickets WHERE id=?", (ticket_id,))
            if not ticket or ticket[0] != user_id:
                _json_response(self, {"ok": False, "error": "Доступ заборонено"}); return
            if 1 <= rating <= 5:
                db_exec("UPDATE tickets SET status='closed', rating=? WHERE id=?", (rating, ticket_id))
            else:
                db_exec("UPDATE tickets SET status='closed' WHERE id=?", (ticket_id,))
            _json_response(self, {"ok": True}); return

        if path == "/api/ticket/message":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"tktmsg:{user_id}", 5, 60):
                _json_response(self, {"ok": False, "error": "Забагато повідомлень. Зачекайте хвилину."}, 429); return
            ticket_id = int(data.get("ticket_id", 0))
            message = _sanitize(str(data.get("message", "")).strip(), 1000)
            username = _sanitize(str(data.get("username", "")).strip(), 64)
            if not user_id or not ticket_id or not message:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            if len(message) > 1000:
                _json_response(self, {"ok": False, "error": "Повідомлення занадто довге (макс. 1000 символів)"}); return
            ticket = db_query_one("SELECT user_id, category FROM tickets WHERE id=? AND user_id=?", (ticket_id, user_id))
            if not ticket:
                _json_response(self, {"ok": False, "error": "Тікет не знайдено"}); return
            db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                    (ticket_id, "user", message, created_at_now()))
            db_exec("UPDATE tickets SET status='open' WHERE id=?", (ticket_id,))
            user_label = f"@{username}" if username else str(user_id)
            try:
                text = (f"🎫 Нове повідомлення у тікеті #{ticket_id} [{ticket[1]}]\n"
                        f"👤 {user_label}:\n\n{message}")
                reply_btn = json.dumps({"inline_keyboard": [[
                    {"text": "✏️ Відповісти", "callback_data": f"tkt_reply_{ticket_id}"}
                ]]})
                p = urllib.parse.urlencode({"chat_id": MY_ID, "text": text, "reply_markup": reply_btn}).encode()
                urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=p), timeout=5)
            except Exception as e:
                logging.warning(f"ticket user msg notify error: {e}")
            _json_response(self, {"ok": True}); return

        if path == "/api/promo":
            if _reject_hidden_service(self, "bonus"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"promo:{user_id}", 5, 300):
                _ip_violation(ip, path, f"promo brute-force uid={user_id}")
                _json_response(self, {"ok": False, "error": "Забагато спроб. Зачекайте 5 хвилин."}, 429); return
            code = _sanitize(str(data.get("code", "")), 32).strip().upper()
            if not code or not user_id:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            already = db_query_one("SELECT 1 FROM used_promo_codes WHERE user_id=? AND code=?", (user_id, code))
            if already:
                _json_response(self, {"ok": False, "error": "Промокод вже використано"}); return
            promo = db_query_one("SELECT bonus_type, bonus_value, uses_left, secret, min_uc, max_uc FROM promo_codes WHERE code=?", (code,))
            if not promo:
                _json_response(self, {"ok": False, "error": "Промокод не знайдено"}); return
            bonus_type, bonus_value, uses_left, is_secret, promo_min_uc, promo_max_uc = promo
            if uses_left is not None and uses_left != -1 and uses_left <= 0:
                _json_response(self, {"ok": False, "error": "Промокод вичерпано"}); return
            was_limited = uses_left is not None and uses_left != -1
            try:
                db_exec("INSERT INTO used_promo_codes (user_id, code) VALUES (?,?)", (user_id, code))
            except Exception:
                if db_query_one("SELECT 1 FROM used_promo_codes WHERE user_id=? AND code=?", (user_id, code)):
                    _json_response(self, {"ok": False, "error": "Промокод вже використано"}); return
                raise
            if was_limited:
                cur = db_exec(
                    "UPDATE promo_codes SET uses_left = uses_left - 1 WHERE code=? AND uses_left > 0",
                    (code,),
                )
                if _exec_rowcount(cur) != 1:
                    db_exec("DELETE FROM used_promo_codes WHERE user_id=? AND code=?", (user_id, code))
                    _json_response(self, {"ok": False, "error": "Промокод вичерпано"}); return
            if bonus_type.startswith("points_"):
                pts = int(bonus_type.split("_")[1])
                add_points(user_id, pts, f"Промокод {code}")
            else:
                db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, created_at) VALUES (?,?,?,?,?,?)",
                        (user_id, bonus_type, bonus_value or 1, promo_min_uc or 0, promo_max_uc or 0, created_at_now()))
            if is_secret:
                grant_achievement(user_id, "secret_seeker")
            if was_limited:
                grant_achievement(user_id, "precise")
            check_achievements(user_id)
            if bonus_type.startswith("discount_custom_"):
                pct = 0
                try: pct = int(bonus_type.split("_")[2])
                except: pass
                bonus_name = _custom_discount_bonus_name(pct, promo_min_uc, promo_max_uc)
            elif bonus_type.startswith("points_"):
                pts = int(bonus_type.split("_")[1])
                bonus_name = f"🪙 {pts} балів"
            else:
                bonus_name = BONUS_TYPES.get(bonus_type, bonus_type)
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "message": f"Бонус активовано: {bonus_name}"}); return

        if path == "/api/submit-review":
            if _reject_hidden_service(self, "reviews"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"review:{user_id}", 3, 3600):
                _json_response(self, {"ok": False, "error": "Забагато відгуків. Зачекайте годину."}, 429); return
            _rv = validate_telegram_init_data(_init_data_from_request(self, data), TOKEN)
            _rv_user = _rv.get("user") if _rv.get("ok") else None
            _rv_user = _rv_user if isinstance(_rv_user, dict) else {}
            username = str(_rv_user.get("username") or "").strip().lstrip("@")[:64]
            if not username:
                username = str(_rv_user.get("first_name") or "").strip()[:64]
            text = str(data.get("text", "")).strip()
            if not text or len(text) < 3:
                _json_response(self, {"ok": False, "error": "Відгук занадто короткий"}); return
            if len(text) > 500:
                _json_response(self, {"ok": False, "error": "Відгук занадто довгий (макс. 500 символів)"}); return
            user_label_str = f"@{username}" if username else str(user_id)
            db_exec("INSERT INTO reviews (user, text) VALUES (?,?)", (user_label_str, text))
            granted = grant_review_discount_for_review(user_id)
            _json_response(self, {
                "ok": True,
                "message": "Відгук збережено!",
                "review_discount_granted": bool(granted),
                "review_discount_available": review_discount_available(user_id),
            }); return

        if path == "/api/claim-stars":
            if _reject_hidden_service(self, "bonus"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"claimstars:{user_id}", 2, 3600):
                _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте годину."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            tg_tag = _sanitize(str(data.get("tg_tag", "")).strip().lstrip("@"), 64)
            bonus_type = str(data.get("bonus_type", "stars_50_prize"))
            stars_map = {"stars_50_prize": 50, "stars_100_prize": 100, "stars_150_prize": 150, "stars_200_prize": 200}
            stars_count = stars_map.get(bonus_type, 0)
            if not stars_count:
                _json_response(self, {"ok": False, "error": "Невідомий тип бонусу"}); return
            if not tg_tag or len(tg_tag) < 3:
                _json_response(self, {"ok": False, "error": "Введіть коректний @тег акаунту Telegram (мін. 3 символи)"}); return
            bonus = db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=? AND used=0 LIMIT 1", (user_id, bonus_type))
            if not bonus:
                _json_response(self, {"ok": False, "error": f"Бонус {BONUS_TYPES.get(bonus_type,'')} недоступний"}); return
            _claim_cur = db_exec("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0", (bonus[0],))
            if _exec_rowcount(_claim_cur) != 1:
                _json_response(self, {"ok": False, "error": f"Бонус {BONUS_TYPES.get(bonus_type,'')} недоступний"}); return
            oid = str(uuid.uuid4()).replace("-", "")[:12].upper()
            db_exec("INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment) VALUES (?,?,?,?,?,?,?,?,?)",
                    (oid, username, f"⭐ {stars_count} Stars (бонус)", "pending", user_id, tg_tag, created_at_now(), 0, "bonus"))
            _send_tg_message(MY_ID, f"⭐ STARS БОНУС!\n🆔 {oid}\n👤 {'@'+username if username else str(user_id)}\n📲 Telegram: @{tg_tag}\n🌟 {stars_count} Stars\n\n⚡ Переведіть зірки вручну акаунту @{tg_tag}")
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "message": f"Заявку прийнято! {stars_count} ⭐ Stars буде нараховано адміном."}); return

        if path == "/api/claim-free-uc":
            if _reject_hidden_service(self, "bonus"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"freeuc:{user_id}", 2, 3600):
                _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте годину."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            player_id = _sanitize(str(data.get("player_id", "")).strip(), 32)
            player_nick = _sanitize(str(data.get("player_nick", "")).strip(), 64)
            bonus_type = str(data.get("bonus_type", "free_uc_60"))
            uc_map = {"free_uc_30": 30, "free_uc_60": 60, "free_uc_120": 120}
            uc_count = uc_map.get(bonus_type, 0)
            if not uc_count:
                _json_response(self, {"ok": False, "error": "Невірний тип бонусу"}, 400); return
            if not _valid_player_id(player_id):
                _ip_violation(ip, path, f"invalid player_id={player_id[:32]}")
                _json_response(self, {"ok": False, "error": "Ігровий ID повинен містити від 5 до 16 цифр"}); return
            bonus = db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=? AND used=0 LIMIT 1", (user_id, bonus_type))
            if not bonus:
                _json_response(self, {"ok": False, "error": f"Бонус {BONUS_TYPES.get(bonus_type,'')} недоступний"}); return
            _claim_cur = db_exec("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0", (bonus[0],))
            if _exec_rowcount(_claim_cur) != 1:
                _json_response(self, {"ok": False, "error": f"Бонус {BONUS_TYPES.get(bonus_type,'')} недоступний"}); return
            oid = str(uuid.uuid4()).replace("-", "")[:12].upper()
            db_exec("INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment, player_nick) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (oid, username, f"🎁 {uc_count} UC Free (бонус)", "pending", user_id, player_id, created_at_now(), 0, "bonus", player_nick or None))
            nick_line = f"\n🪪 Нік: {player_nick}" if player_nick else ""
            _send_tg_message(MY_ID, f"🎁 БЕЗКОШТОВНІ UC!\n🆔 {oid}\n👤 {'@'+username if username else str(user_id)}\n🎮 ID: {player_id}{nick_line}\n💵 {uc_count} UC (безкоштовно)")
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "message": f"Заявку прийнято! {uc_count} UC буде нараховано."}); return

        if path == "/api/points/spend":
            if _reject_hidden_service(self, "points"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"pts:{user_id}", 10, 60):
                _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте."}, 429); return
            item_id = str(data.get("item_id", ""))
            all_items = get_all_points_shop_items()
            item = next((i for i in all_items if i["id"] == item_id), None)
            if not item:
                _json_response(self, {"ok": False, "error": "Невідомий товар"}); return
            actual_cost = item["cost"]
            pts = get_points(user_id)
            if pts < actual_cost:
                _json_response(self, {"ok": False, "error": f"Недостатньо балів. Потрібно {actual_cost}, є {pts}"}); return
            db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,0)", (user_id,))
            cur = db_exec(
                "UPDATE user_points SET points = points - ? WHERE user_id=? AND points >= ?",
                (actual_cost, user_id, actual_cost),
            )
            if _exec_rowcount(cur) != 1:
                pts = get_points(user_id)
                _json_response(self, {"ok": False, "error": f"Недостатньо балів. Потрібно {actual_cost}, є {pts}"}); return
            db_exec("INSERT INTO user_points_tx (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
                    (user_id, -actual_cost, f"Покупка: {item['name']}", created_at_now()))
            if item["bonus_type"] == "extra_spin":
                db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                        (user_id, "extra_spin", 1, created_at_now()))
            else:
                db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                        (user_id, item["bonus_type"], 1, created_at_now()))
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "message": f"✅ {item['name']} додано! Залишок балів: {pts - actual_cost}"}); return

        if path == "/api/wheel/spin-free":
            if _reject_hidden_service(self, "wheel"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"wheelf:{user_id}", 3, 60):
                _json_response(self, {"ok": False, "error": "Забагато спроб крутити колесо."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            gate = shop_plus.channel_gate_block_payload(user_id)
            if gate:
                _json_response(self, gate, 403); return
            db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (user_id,))
            now_stamp = created_at_now()
            cutoff = (datetime.now() - timedelta(seconds=86400)).strftime("%Y-%m-%d %H:%M:%S")
            daily_cur = db_exec(
                "UPDATE wheel_data SET last_free_spin=? WHERE user_id=? AND (last_free_spin IS NULL OR last_free_spin='' OR last_free_spin<=?)",
                (now_stamp, user_id, cutoff),
            )
            consumed_daily = _exec_rowcount(daily_cur) == 1
            if not consumed_daily:
                extra = db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin' AND used=0 LIMIT 1", (user_id,))
                consumed_extra = False
                if extra:
                    extra_cur = db_exec("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0", (extra[0],))
                    consumed_extra = _exec_rowcount(extra_cur) == 1
                if not consumed_extra:
                    wheel_data = db_query_one("SELECT last_free_spin FROM wheel_data WHERE user_id=?", (user_id,))
                    try:
                        last = datetime.strptime((wheel_data[0] if wheel_data else ""), "%Y-%m-%d %H:%M:%S")
                        seconds_left = max(0, int(86400 - (datetime.now() - last).total_seconds()))
                    except Exception:
                        seconds_left = 0
                    _json_response(self, {"ok": False, "error": "Ще не можна крутити", "seconds_left": seconds_left}); return
            prize = spin_wheel_random(FREE_WHEEL_PRIZES)
            messages = deliver_wheel_prize(user_id, username, prize, notify=False)
            schedule_wheel_notifications(user_id, messages)
            threading.Thread(target=check_achievements, args=(user_id,), daemon=True).start()
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "prize": prize}); return

        if path == "/api/wheel/spin-paid":
            if _reject_hidden_service(self, "wheel"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"wheelp:{user_id}", 5, 300):
                _json_response(self, {"ok": False, "error": "Забагато запитів на платне колесо."}, 429); return
            username = _sanitize(str(data.get("username", "")), 64)
            cur = db_exec("INSERT INTO pending_wheel_spins (user_id, username, created_at) VALUES (?,?,?)",
                    (user_id, username, created_at_now()))
            spin_id = cur.lastrowid
            db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (user_id,))
            user_label_str = f"@{username}" if username else str(user_id)
            try:
                ok_btn = json.dumps({"inline_keyboard": [[
                    {"text": "🎰 Крутнути колесо", "callback_data": f"wspin_{spin_id}"},
                    {"text": "❌ Відхилити", "callback_data": f"wdeny_{spin_id}"}
                ]]})
                params = urllib.parse.urlencode({
                    "chat_id": MY_ID,
                    "text": f"🎰 ПЛАТНЕ КОЛЕСО!\n🆔 #{spin_id}\n👤 {user_label_str}\n💵 {get_paid_wheel_price()} грн",
                    "reply_markup": ok_btn
                }).encode()
                req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=params)
                urllib.request.urlopen(req, timeout=5)
            except Exception as e:
                logging.warning(f"wheel notify failed: {e}")
            invalidate_user_read_cache(user_id)
            _json_response(self, {"ok": True, "message": "Заявку надіслано! Адмін підтвердить і крутне колесо."}); return

        if path == "/api/admin/auth":
            init_data = _init_data_from_request(self, data)
            if init_data:
                result = validate_telegram_init_data(init_data, TOKEN)
                if not result.get("ok"):
                    _json_response(self, {"ok": False, "error": result.get("error") or "invalid initData"}); return
                user_id = int(result["user_id"])
                if not user_id or not is_admin(user_id):
                    _json_response(self, {"ok": False, "error": "not admin"}); return
                token = _issue_admin_session(user_id)
                _json_response(self, {"ok": True, "token": token}); return
            pwd = str(data.get("password", ""))
            if not admin_password_configured(ADMIN_PASSWORD):
                _json_response(self, {"ok": False, "error": "ADMIN_PASSWORD is not configured"}, 403); return
            lock_left = _admin_web_lock_remaining(ip)
            if lock_left:
                logging.warning(f"[SECURITY] Admin password login blocked by lockout from {ip}")
                _json_response(self, {"ok": False, "error": "Забагато невдалих спроб. Спробуйте пізніше."}, 429); return
            if not admin_password_matches(pwd, ADMIN_PASSWORD):
                logging.warning(f"[SECURITY] Failed admin login from {ip}")
                _admin_web_record_failure(ip)
                if _admin_web_lock_remaining(ip):
                    _json_response(self, {"ok": False, "error": "Забагато невдалих спроб. Спробуйте пізніше."}, 429); return
                _json_response(self, {"ok": False, "error": "Невірний пароль."}, 403); return
            _admin_web_reset_failures(ip)
            token = _issue_admin_session(0)
            _json_response(self, {"ok": True, "token": token}); return

        if path == "/api/admin/verify-session":
            token = _admin_token_from_request(self) or str(data.get("token", ""))
            if not token:
                _json_response(self, {"ok": False}); return
            session = _admin_sessions.get(token)
            if session:
                s_uid, s_exp = session
                if time.time() < s_exp and _admin_session_user_still_admin(token, session):
                    _json_response(self, {"ok": True, "user_id": s_uid}); return
                elif time.time() >= s_exp:
                    del _admin_sessions[token]
            _json_response(self, {"ok": False}); return

        if path == "/api/admin/action":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            order_id = str(data.get("order_id", ""))
            action = str(data.get("action", ""))
            res = db_query_one("SELECT chat_id, pack, user, player_id, status FROM orders WHERE id=?", (order_id,))
            if not res:
                _json_response(self, {"ok": False, "error": "Замовлення не знайдено"}); return
            chat_id, pack, user, player_id, order_status = res
            if action == "ok":
                if str(order_status or "") == "done":
                    _json_response(self, {"ok": True, "message": f"Замовлення {order_id} вже виконано"}); return
                if str(order_status or "") != "pending":
                    _json_response(self, {"ok": False, "error": "Замовлення вже оброблено"}); return
                cur = db_exec(
                    "UPDATE orders SET status='done', completed_at=? WHERE id=? AND status=?",
                    (created_at_now(), order_id, "pending"),
                )
                if _exec_rowcount(cur) != 1:
                    _json_response(self, {"ok": False, "error": "Замовлення вже оброблено"}); return
                amount_row = db_query_one("SELECT amount FROM orders WHERE id=?", (order_id,))
                growth_features.process_completed_order_rewards(order_id, chat_id, amount_row[0] if amount_row else 0)
                shop_plus.on_order_completed(order_id, chat_id, amount_row[0] if amount_row else 0, pack, send_share=True)
                try:
                    gift_certificates.on_payment_confirmed(order_id)
                except Exception as gift_exc:
                    logging.warning("gift cert issue after admin confirm failed: %s", gift_exc)
                if "Мікс UC" in pack:
                    done_msg = i18n.tu(chat_id, "order_done_mix", pack=pack)
                else:
                    done_msg = i18n.tu(chat_id, "order_done", pack=pack)
                _send_tg_message(chat_id, done_msg, reply_markup=shop_plus.share_markup(chat_id))
                check_achievements(chat_id)
                push_notification(chat_id, "order_done", done_msg)
                invalidate_user_read_cache(chat_id)
                _json_response(self, {"ok": True, "message": f"Замовлення {order_id} виконано"}); return
            elif action == "channel":
                result = shop_plus.publish_completed_order(order_id)
                _json_response(self, result, 200 if result.get("ok") else 400); return
            elif action == "no":
                if not cancel_order_and_refund(order_id):
                    _json_response(self, {"ok": False, "error": "Замовлення вже оброблено"}); return
                cancel_msg = i18n.tu(chat_id, "order_canceled", pack=pack)
                _send_tg_message(chat_id, cancel_msg)
                push_notification(chat_id, "order_canceled", cancel_msg)
                invalidate_user_read_cache(chat_id)
                _json_response(self, {"ok": True, "message": f"Замовлення {order_id} відхилено"}); return
            _json_response(self, {"ok": False, "error": "Невідома дія"}); return

        if path == "/api/admin/approve-wheel":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            spin_id = int(data.get("spin_id", 0))
            spin = db_query_one("SELECT user_id, username, status FROM pending_wheel_spins WHERE id=?", (spin_id,))
            if not spin:
                _json_response(self, {"ok": False, "error": "Запит не знайдено"}); return
            if spin[2] != "pending":
                _json_response(self, {"ok": False, "error": "Вже оброблено"}); return
            prize = spin_wheel_random(PAID_WHEEL_PRIZES)
            cur = db_exec(
                "UPDATE pending_wheel_spins SET status='done', prize_id=? WHERE id=? AND status='pending'",
                (prize["id"], spin_id),
            )
            if _exec_rowcount(cur) != 1:
                _json_response(self, {"ok": False, "error": "Вже оброблено"}); return
            db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (spin[0],))
            db_exec("UPDATE wheel_data SET paid_spin_count=paid_spin_count+1 WHERE user_id=?", (spin[0],))
            deliver_wheel_prize(spin[0], spin[1], prize)
            check_achievements(spin[0])
            invalidate_user_read_cache(spin[0])
            _json_response(self, {"ok": True, "message": f"Колесо крутнуто! Приз: {prize['name']}", "prize": prize}); return

        if path == "/api/admin/toggle-admin":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target_id = _parse_int(data.get("user_id"), 0) or 0
            action = str(data.get("action", ""))
            if not target_id:
                _json_response(self, {"ok": False, "error": "Невірний user_id"}); return
            if target_id == MY_ID:
                _json_response(self, {"ok": False, "error": "Не можна змінити власника"}); return
            if action == "add":
                db_exec("INSERT OR IGNORE INTO admins (id) VALUES (?)", (target_id,))
                _json_response(self, {"ok": True, "message": f"Адмін {target_id} доданий"}); return
            elif action == "remove":
                db_exec("DELETE FROM admins WHERE id=?", (target_id,))
                _json_response(self, {"ok": True, "message": f"Адмін {target_id} видалений"}); return
            _json_response(self, {"ok": False, "error": "Невідома дія"}); return

        if path == "/api/admin/create-promo":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            code = str(data.get("code", "")).strip().upper()
            bonus_type = str(data.get("bonus_type", ""))
            uses = int(data.get("uses", -1))
            is_secret = int(bool(data.get("secret", False)))
            promo_min_uc = int(data.get("min_uc", 0))
            promo_max_uc = int(data.get("max_uc", 0))
            discount_pct = int(data.get("discount_pct", 0))
            if not code or not bonus_type:
                _json_response(self, {"ok": False, "error": "Заповни всі поля"}); return
            if bonus_type == "discount_custom":
                if discount_pct < 1 or discount_pct > 99:
                    _json_response(self, {"ok": False, "error": "Відсоток знижки має бути від 1 до 99"}); return
                if promo_min_uc < 0 or promo_max_uc < 0 or (promo_max_uc > 0 and promo_min_uc > promo_max_uc):
                    _json_response(self, {"ok": False, "error": "Невірний діапазон UC"}); return
                bonus_type = f"discount_custom_{discount_pct}"
                all_types_ok = True
            else:
                all_types = list(BONUS_TYPES.keys())
                all_types_ok = bonus_type in all_types
            if not all_types_ok:
                _json_response(self, {"ok": False, "error": "Невідомий тип бонусу"}); return
            existing = db_query_one("SELECT 1 FROM promo_codes WHERE code=?", (code,))
            if existing:
                _json_response(self, {"ok": False, "error": "Промокод вже існує"}); return
            db_exec(
                "INSERT INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at, secret, min_uc, max_uc) VALUES (?,?,?,?,?,?,?,?,?)",
                (code, bonus_type, 1, uses, uses, created_at_now(), is_secret, promo_min_uc, promo_max_uc)
            )
            db_exec("DELETE FROM used_promo_codes WHERE code=?", (code,))
            _json_response(self, {"ok": True, "message": f"Промокод {code} створено"}); return

        if path == "/api/admin/delete-promo":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            code = str(data.get("code", "")).strip().upper()
            if not code:
                _json_response(self, {"ok": False, "error": "Вкажи код"}); return
            db_exec("DELETE FROM promo_codes WHERE code=?", (code,))
            db_exec("DELETE FROM used_promo_codes WHERE code=?", (code,))
            _json_response(self, {"ok": True, "message": f"Промокод {code} видалено"}); return

        if path == "/api/admin/delete-review":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            review_id = _parse_int(data.get("review_id"), 0) or 0
            if not review_id:
                _json_response(self, {"ok": False, "error": "Невірний ID"}); return
            id_col = _reviews_id_column()
            db_exec(f"DELETE FROM reviews WHERE {id_col}=?", (review_id,))
            _json_response(self, {"ok": True, "message": "Відгук видалено"}); return

        if path == "/api/admin/update-price":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            pack_name = str(data.get("pack_name", ""))
            price = int(data.get("price", 0))
            if is_discontinued_tg_gift(pack_name) or pack_name not in ALL_PACKS:
                _json_response(self, {"ok": False, "error": DISCONTINUED_TG_GIFT_ERROR if is_discontinued_tg_gift(pack_name) else "Пак не знайдено"}); return
            if price < 1:
                _json_response(self, {"ok": False, "error": "Невірна ціна"}); return
            db_exec("INSERT OR REPLACE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)",
                    (pack_name, price, created_at_now()))
            invalidate_prices_cache()
            notify_price_drops_now()
            _json_response(self, {"ok": True, "message": f"Ціна оновлена: {pack_name} → {price} грн"}); return

        if path == "/api/admin/reset-price":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            pack_name = str(data.get("pack_name", ""))
            db_exec("DELETE FROM price_overrides WHERE pack_name=?", (pack_name,))
            invalidate_prices_cache()
            notify_price_drops_now()
            reset_msg = "Ціна скинута. Пак знову бере автоціну або базову ціну"
            _json_response(self, {"ok": True, "message": reset_msg}); return

        if path == "/api/admin/points-shop-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            overrides = {r[0]: r[1] for r in db_query("SELECT item_id, cost FROM points_price_overrides")}
            hidden_set = {r[0] for r in db_query("SELECT item_id FROM hidden_points_items")}
            result = {}
            for item in POINTS_SHOP:
                result[item["id"]] = {
                    "name": item["name"],
                    "base": item["cost"],
                    "current": overrides.get(item["id"], item["cost"]),
                    "is_custom": False,
                    "is_hidden": item["id"] in hidden_set
                }
            custom = db_query("SELECT id, name, cost FROM custom_points_items ORDER BY created_at")
            for c in custom:
                result[c[0]] = {"name": c[1], "base": c[2], "current": c[2], "is_custom": True, "is_hidden": c[0] in hidden_set}
            _json_response(self, {"ok": True, "items": result}); return

        if path == "/api/admin/update-points-price":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            item_id = str(data.get("item_id", ""))
            cost = int(data.get("cost", 0))
            if not any(i["id"] == item_id for i in POINTS_SHOP):
                _json_response(self, {"ok": False, "error": "Товар не знайдено (кастомні ціни можна змінити через картку)"}); return
            if cost < 1:
                _json_response(self, {"ok": False, "error": "Ціна має бути більше 0"}); return
            db_exec("INSERT OR REPLACE INTO points_price_overrides (item_id, cost, updated_at) VALUES (?,?,?)",
                    (item_id, cost, created_at_now()))
            _json_response(self, {"ok": True, "message": f"Ціну оновлено: {item_id} → {cost} балів"}); return

        if path == "/api/admin/reset-points-price":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            item_id = str(data.get("item_id", ""))
            db_exec("DELETE FROM points_price_overrides WHERE item_id=?", (item_id,))
            _json_response(self, {"ok": True, "message": "Ціну скинуто до базової"}); return

        if path == "/api/admin/add_points_item":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            name = (data.get("name") or "").strip()
            cost = int(data.get("cost", 0))
            bonus_type = (data.get("bonus_type") or "").strip()
            valid_types = ["free_uc_30","free_uc_60","free_uc_120","discount_small_1","discount_small_2",
                           "discount_medium_1","discount_medium_2","extra_spin"]
            if not name:
                _json_response(self, {"ok": False, "error": "Введіть назву"}); return
            if cost < 1:
                _json_response(self, {"ok": False, "error": "Ціна має бути більше 0"}); return
            if bonus_type not in valid_types:
                _json_response(self, {"ok": False, "error": "Невірний тип бонусу"}); return
            item_id = f"custom_{int(time.time())}"
            db_exec("INSERT INTO custom_points_items (id, name, cost, bonus_type, created_at) VALUES (?,?,?,?,?)",
                    (item_id, name, cost, bonus_type, created_at_now()))
            _json_response(self, {"ok": True, "message": f"Приз «{name}» додано!"}); return

        if path == "/api/admin/delete_points_item":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            item_id = str(data.get("item_id", ""))
            if not item_id.startswith("custom_"):
                _json_response(self, {"ok": False, "error": "Можна видаляти лише кастомні призи"}); return
            db_exec("DELETE FROM custom_points_items WHERE id=?", (item_id,))
            _json_response(self, {"ok": True, "message": "Приз видалено"}); return

        if          path == "/api/admin/update-tg-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            updated = []
            stars_rate_raw = data.get("stars_rate")
            if stars_rate_raw is not None:
                try:
                    rate = float(str(stars_rate_raw).replace(",", "."))
                    if rate <= 0: raise ValueError
                    set_setting("stars_rate", str(rate))
                    updated.append(f"Курс зірок → {rate} грн/⭐")
                except Exception as _e:
                    import traceback
                    logging.error(f"[TG-PRICES] FAILED raw={stars_rate_raw!r} err={_e!r}\n{traceback.format_exc()}")
                    _json_response(self, {"ok": False, "error": f"V2: {_e}"}); return
            if data.get("stars_min") is not None:
                try:
                    stars_min = int(data.get("stars_min"))
                    if stars_min < 1: raise ValueError
                    set_setting("tg_stars_min", str(stars_min))
                    updated.append(f"Мін. зірок → {stars_min}")
                except Exception:
                    _json_response(self, {"ok": False, "error": "Невірний мінімум зірок"}); return
            if data.get("stars_max") is not None:
                try:
                    stars_max = int(data.get("stars_max"))
                    if stars_max < get_stars_min(): raise ValueError
                    set_setting("tg_stars_max", str(stars_max))
                    updated.append(f"Макс. зірок → {stars_max}")
                except Exception:
                    _json_response(self, {"ok": False, "error": "Невірний максимум зірок"}); return
            prem_ids = {p["id"] for p in PREMIUM_PACKS_BASE}
            for key, val in data.items():
                if key.endswith("_price") and key[:-len("_price")] in prem_ids:
                    pack_id = key[:-len("_price")]
                    try:
                        price = int(val)
                        if price < 1: raise ValueError
                        set_setting(f"{pack_id}_price", str(price))
                        label = next((p["label"] for p in PREMIUM_PACKS_BASE if p["id"] == pack_id), pack_id)
                        updated.append(f"{label} → {price} грн")
                    except Exception:
                        _json_response(self, {"ok": False, "error": f"Невірна ціна для {key}"}); return
            if not updated:
                _json_response(self, {"ok": False, "error": "Нічого не оновлено"}); return
            invalidate_prices_cache()
            _json_response(self, {"ok": True, "message": "Оновлено: " + ", ".join(updated)}); return

        if path == "/api/admin/reset-tg-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            key = str(data.get("key", ""))
            prem_ids = {p["id"] for p in PREMIUM_PACKS_BASE}
            if key == "stars_rate":
                db_exec("DELETE FROM settings WHERE key='stars_rate'")
                invalidate_settings_cache("stars_rate")
            elif key.endswith("_price") and key[:-len("_price")] in prem_ids:
                db_exec("DELETE FROM settings WHERE key=?", (key,))
                invalidate_settings_cache(key)
            else:
                _json_response(self, {"ok": False, "error": "Невідомий ключ"}); return
            invalidate_prices_cache()
            _json_response(self, {"ok": True, "message": "Скинуто до базового"}); return

        if path == "/api/admin/grant-achievement":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target_id = _parse_int(data.get("user_id"), 0) or 0
            ach_id = str(data.get("achievement_id", ""))
            if not target_id or ach_id not in ACHIEVEMENTS:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            granted = grant_achievement(target_id, ach_id)
            if granted:
                _json_response(self, {"ok": True, "message": f"Досягнення {ach_id} видано"}); return
            _json_response(self, {"ok": False, "error": "Досягнення вже є"}); return

        if path == "/api/admin/revoke-achievement":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target_id = _parse_int(data.get("user_id"), 0) or 0
            ach_id = str(data.get("achievement_id", ""))
            if not target_id or not ach_id:
                _json_response(self, {"ok": False, "error": "Невірні дані"}); return
            db_exec("DELETE FROM user_achievements WHERE user_id=? AND achievement_id=?", (target_id, ach_id))
            _json_response(self, {"ok": True, "message": f"Досягнення {ach_id} відкликано"}); return

        if path == "/api/admin/set_policy":
            pwd = _admin_token_from_request(self)
            ok_adm, err_adm = is_trusted_admin_post(ip, pwd)
            if not ok_adm:
                _json_response(self, {"ok": False, "error": err_adm}, 403); return
            new_policy = (data.get("policy") or "").strip()
            if not new_policy:
                _json_response(self, {"ok": False, "error": "Порожній текст"}); return
            set_setting("policy_text", new_policy)
            _json_response(self, {"ok": True}); return

        if path == "/api/admin/ban-user":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target_uid = _parse_int(data.get("user_id"), 0) or 0
            action = str(data.get("action", "ban"))
            reason = str(data.get("reason", "Заблокований адміном"))
            if not target_uid:
                _json_response(self, {"ok": False, "error": "user_id required"}); return
            if action == "unban":
                db_exec("DELETE FROM banned_users WHERE user_id=?", (target_uid,))
                invalidate_user_read_cache(target_uid)
                _json_response(self, {"ok": True, "message": f"✅ Користувача {target_uid} розблоковано"}); return
            else:
                db_exec("INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)", (target_uid, reason, created_at_now()))
                invalidate_user_read_cache(target_uid)
                _json_response(self, {"ok": True, "message": f"🚫 Користувача {target_uid} заблоковано"}); return

        if path == "/api/admin/delete-bonus":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            bonus_id = _parse_int(data.get("bonus_id"), 0) or 0
            if not bonus_id:
                _json_response(self, {"ok": False, "error": "bonus_id required"}, 400); return
            existing_bonus = db_query_one("SELECT id FROM user_bonuses WHERE id=?", (bonus_id,))
            if not existing_bonus:
                _json_response(self, {"ok": False, "error": "Бонус не знайдено"}, 404); return
            bonus_owner = db_query_one("SELECT user_id FROM user_bonuses WHERE id=?", (bonus_id,))
            db_exec("DELETE FROM user_bonuses WHERE id=?", (bonus_id,))
            if bonus_owner:
                invalidate_user_read_cache(bonus_owner[0])
            _json_response(self, {"ok": True, "message": "Бонус видалено"}); return

        if path == "/api/admin/adjust-points":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target_uid2 = _parse_int(data.get("user_id"), 0) or 0
            delta2 = _parse_int(data.get("delta"), None)
            if not target_uid2:
                _json_response(self, {"ok": False, "error": "user_id required"}, 400); return
            if delta2 is None:
                _json_response(self, {"ok": False, "error": "Невірне значення балів"}, 400); return
            db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,0)", (target_uid2,))
            cur_pts_row = db_query_one("SELECT points FROM user_points WHERE user_id=?", (target_uid2,))
            cur_pts = _parse_int(cur_pts_row[0], 0) if cur_pts_row else 0
            new_pts_val = max(0, cur_pts + delta2)
            applied_delta = new_pts_val - cur_pts
            db_exec("UPDATE user_points SET points=? WHERE user_id=?", (new_pts_val, target_uid2))
            if applied_delta:
                db_exec("INSERT INTO user_points_tx (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
                        (target_uid2, applied_delta, "Адмін змінив бали", created_at_now()))
            new_pts = get_points(target_uid2)
            invalidate_user_read_cache(target_uid2)
            _json_response(self, {"ok": True, "message": f"Баланс оновлено: {'+' if delta2>=0 else ''}{delta2} → {new_pts} балів", "new_points": new_pts}); return
        if path == "/api/admin/add-card":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            bank_name = _sanitize(str(data.get("bank_name") or ""), 60).strip()
            card_number = (data.get("card_number") or "").strip().replace(" ", "")
            holder_name = _sanitize(str(data.get("holder_name") or ""), 80).strip()
            note = _sanitize(str(data.get("note") or ""), 160).strip()
            if not bank_name:
                _json_response(self, {"ok": False, "error": "Введіть назву банку"}); return
            if len(card_number) < 13 or len(card_number) > 19 or not card_number.isdigit():
                _json_response(self, {"ok": False, "error": "Невірний номер картки (тільки цифри, від 13 до 19)"}); return
            db_exec(
                "INSERT INTO payment_cards (bank_name, card_number, is_active, added_at, holder_name, note) VALUES (?,?,1,?,?,?)",
                (bank_name, card_number, created_at_now(), holder_name or None, note or None),
            )
            _json_response(self, {"ok": True, "message": f"Картку {bank_name} додано"}); return

        if path == "/api/admin/update-card":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            try:
                card_id = int(data.get("card_id", 0))
            except (TypeError, ValueError):
                card_id = 0
            if not card_id:
                _json_response(self, {"ok": False, "error": "card_id required"}, 400); return
            existing = db_query_one("SELECT id FROM payment_cards WHERE id=?", (card_id,))
            if not existing:
                _json_response(self, {"ok": False, "error": "Картку не знайдено"}, 404); return
            bank_name = _sanitize(str(data.get("bank_name") or ""), 60).strip()
            card_number = (data.get("card_number") or "").strip().replace(" ", "")
            holder_name = _sanitize(str(data.get("holder_name") or ""), 80).strip()
            note = _sanitize(str(data.get("note") or ""), 160).strip()
            if not bank_name:
                _json_response(self, {"ok": False, "error": "Введіть назву банку"}, 400); return
            if len(card_number) < 13 or len(card_number) > 19 or not card_number.isdigit():
                _json_response(self, {"ok": False, "error": "Невірний номер картки (тільки цифри, від 13 до 19)"}, 400); return
            db_exec(
                "UPDATE payment_cards SET bank_name=?, card_number=?, holder_name=?, note=? WHERE id=?",
                (bank_name, card_number, holder_name or None, note or None, card_id),
            )
            _json_response(self, {"ok": True, "message": f"Картку {bank_name} оновлено"}); return

        if path == "/api/admin/delete-card":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            card_id = int(data.get("card_id", 0))
            if not card_id:
                _json_response(self, {"ok": False, "error": "card_id required"}); return
            db_exec("DELETE FROM payment_cards WHERE id=?", (card_id,))
            _json_response(self, {"ok": True, "message": "Картку видалено"}); return

        if path == "/api/admin/toggle-card":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            card_id = int(data.get("card_id", 0))
            db_exec("UPDATE payment_cards SET is_active=CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id=?", (card_id,))
            _json_response(self, {"ok": True}); return

        if path == "/api/admin/save-crypto-wallet":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            code = str(data.get("code") or "").strip().upper()
            if code not in CRYPTO_WALLET_CODES:
                _json_response(self, {"ok": False, "error": "Невідомий криптогаманець"}, 400); return
            address, addr_err = _validate_crypto_address(data.get("address"))
            if addr_err:
                _json_response(self, {"ok": False, "error": addr_err}, 400); return
            memo = _sanitize(str(data.get("memo") or ""), 120).strip()
            enabled_raw = data.get("enabled")
            if enabled_raw is None:
                enabled = 1 if address else 0
            else:
                enabled = 1 if str(enabled_raw).strip().lower() in ("1", "true", "yes", "on") or enabled_raw is True else 0
            if enabled and not address:
                _json_response(self, {"ok": False, "error": "Спочатку вставте адресу гаманця"}, 400); return
            _ensure_crypto_wallet_rows()
            db_exec(
                "UPDATE crypto_wallets SET address=?, memo=?, enabled=?, updated_at=? WHERE code=?",
                (address, memo or None, enabled, created_at_now(), code),
            )
            _json_response(self, {"ok": True, "message": f"Гаманець {code} збережено", "wallets": _admin_crypto_wallets_payload()}); return

        if path == "/api/admin/toggle-crypto-wallet":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            code = str(data.get("code") or "").strip().upper()
            if code not in CRYPTO_WALLET_CODES:
                _json_response(self, {"ok": False, "error": "Невідомий криптогаманець"}, 400); return
            _ensure_crypto_wallet_rows()
            row = db_query_one("SELECT address, enabled FROM crypto_wallets WHERE code=?", (code,))
            if not row:
                _json_response(self, {"ok": False, "error": "Гаманець не знайдено"}, 404); return
            new_enabled = 0 if int(row[1] or 0) else 1
            if new_enabled and not str(row[0] or "").strip():
                _json_response(self, {"ok": False, "error": "Спочатку вставте адресу гаманця"}, 400); return
            db_exec(
                "UPDATE crypto_wallets SET enabled=?, updated_at=? WHERE code=?",
                (new_enabled, created_at_now(), code),
            )
            _json_response(self, {"ok": True, "enabled": bool(new_enabled), "wallets": _admin_crypto_wallets_payload()}); return

        if path == "/api/admin/fragment-delivery/toggle":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            enabled_raw = (data or {}).get("enabled")
            enabled = enabled_raw is True or str(enabled_raw).strip().lower() in ("1", "true", "yes", "on")
            fragment_delivery.set_enabled(enabled)
            log_admin_action(MY_ID, "FRAGMENT_AUTO_DELIVERY", "enabled" if enabled else "disabled")
            payload = fragment_delivery.admin_status()
            payload["message"] = "Автовидачу Fragment увімкнено" if enabled else "Автовидачу Fragment вимкнено"
            _json_response(self, payload); return

        if path == "/api/admin/fragment-delivery/owner-notifications":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            try:
                fd_notifications = owner_alerts.save_settings(data)
            except ValueError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, 400); return
            log_admin_action(MY_ID, "OWNER_NOTIFICATIONS", json.dumps(fd_notifications))
            _json_response(self, {"ok": True, "owner_notifications": fd_notifications, "message": "Налаштування сповіщень збережено"}); return

        if path == "/api/admin/fragment-delivery/payment-method":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            fd_method = str((data or {}).get("payment_method") or "").strip()
            if not fragment_delivery.set_payment_method(fd_method):
                _json_response(self, {"ok": False, "error": "Валюта має бути auto, usdt_ton або ton"}, 400); return
            saved_method = fragment_delivery.payment_method_setting()
            log_admin_action(MY_ID, "FRAGMENT_PAYMENT_METHOD", f"method={saved_method}")
            payload = fragment_delivery.admin_status()
            payload["message"] = {
                "auto": "Валюта оплати: Авто (USDT / TON)",
                "usdt_ton": "Валюта оплати: USDT (TON)",
                "ton": "Валюта оплати: TON",
            }.get(saved_method, "Збережено")
            _json_response(self, payload); return

        if path in ("/api/admin/fragment/test-send", "/api/admin/fragment-delivery/test-send"):
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = fragment_delivery.admin_test_send(
                (data or {}).get("recipient_username"),
                (data or {}).get("product_type"),
                (data or {}).get("amount"),
                payment_method=(data or {}).get("payment_method"),
            )
            log_admin_action(MY_ID, "FRAGMENT_TEST_SEND", f"status={result.get('status')} test={result.get('test_id') or ''}")
            result = json.loads(fragment_delivery.redact(json.dumps(result, ensure_ascii=False)))
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/fragment/clear-tests":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            fd_raw_id = data.get("order_id") if isinstance(data, dict) else None
            fd_test_id = None
            if fd_raw_id is not None and str(fd_raw_id).strip() != "":
                if not isinstance(fd_raw_id, str):
                    _json_response(self, {"ok": False, "error": "order_id має бути рядком"}, 400); return
                fd_test_id = fd_raw_id.strip()
            try:
                fd_deleted = fragment_delivery.delete_test_deliveries(fd_test_id)
            except ValueError:
                _json_response(self, {"ok": False, "error": "Можна видаляти лише тестові записи TEST-"}, 400); return
            log_admin_action(MY_ID, "FRAGMENT_CLEAR_TESTS", f"order={fd_test_id or '*'} deleted={fd_deleted}")
            _json_response(self, {"ok": True, "deleted": int(fd_deleted)}); return

        if path == "/api/admin/fragment-delivery/retry":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            fd_order_id = str((data or {}).get("order_id") or "").strip()
            if not fd_order_id:
                _json_response(self, {"ok": False, "error": "order_id required"}, 400); return
            result = fragment_delivery.deliver_order(fd_order_id, retry=True, trigger="admin_retry")
            log_admin_action(MY_ID, "FRAGMENT_RETRY", f"order={fd_order_id} status={result.get('status')}")
            payload = fragment_delivery.admin_status()
            payload["ok"] = bool(result.get("ok"))
            payload["delivery_status"] = result.get("status")
            if result.get("ok"):
                payload["message"] = f"Замовлення {fd_order_id} видано через Fragment"
            else:
                payload["error"] = fragment_delivery.redact(result.get("reason") or "Не вдалося видати")
            _json_response(self, payload, 200 if result.get("ok") else 400); return

        if path == "/api/admin/save-fragment-pricing":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            enabled_raw = data.get("enabled")
            enabled = "1" if (enabled_raw is True or str(enabled_raw).strip().lower() in ("1", "true", "yes", "on")) else "0"
            try:
                markup = float(str(data.get("markup_pct", fragment_markup_pct())).replace(",", "."))
            except (TypeError, ValueError):
                _json_response(self, {"ok": False, "error": "Невірна націнка"}, 400); return
            if not math.isfinite(markup) or markup < 0 or markup > 500:
                _json_response(self, {"ok": False, "error": "Націнка має бути від 0 до 500%"}, 400); return
            set_setting("fragment_auto_price_enabled", enabled)
            set_setting("fragment_markup_pct", str(markup))
            invalidate_prices_cache()
            _json_response(self, {
                "ok": True,
                "message": "Налаштування Fragment збережено",
                "fragment_auto_price_enabled": fragment_auto_price_enabled(),
                "fragment_markup_pct": fragment_markup_pct(),
            }); return

        if path == "/api/admin/refresh-fragment-prices":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            snap = fragment_prices.fetch_fragment_prices(force=True)
            payload = fragment_prices.public_fragment_payload(snap)
            payload["fragment_auto_price_enabled"] = fragment_auto_price_enabled()
            payload["fragment_markup_pct"] = fragment_markup_pct()
            _json_response(self, payload); return

        if path == "/api/admin/toggle-points-item":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            item_id = str(data.get("item_id", ""))
            if not item_id:
                _json_response(self, {"ok": False, "error": "item_id required"}); return
            existing = db_query_one("SELECT item_id FROM hidden_points_items WHERE item_id=?", (item_id,))
            if existing:
                db_exec("DELETE FROM hidden_points_items WHERE item_id=?", (item_id,))
                _json_response(self, {"ok": True, "hidden": False, "message": "Товар показано в магазині"}); return
            else:
                db_exec("INSERT OR IGNORE INTO hidden_points_items (item_id) VALUES (?)", (item_id,))
                _json_response(self, {"ok": True, "hidden": True, "message": "Товар прихований з магазину"}); return

        if path == "/api/admin/create-sale":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            name = (data.get("name") or "").strip()
            pct = int(data.get("pct", 0))
            categories = data.get("categories", [])
            expires = (data.get("expires") or "").strip()
            if not name:
                _json_response(self, {"ok": False, "error": "Введіть назву акції"}); return
            if pct < 1 or pct > 90:
                _json_response(self, {"ok": False, "error": "Відсоток: 1–90"}); return
            if not categories:
                _json_response(self, {"ok": False, "error": "Оберіть хоча б одну категорію"}); return
            sale = {"name": name, "pct": pct, "categories": categories}
            if expires:
                sale["expires"] = expires
            set_setting("active_sale", json.dumps(sale, ensure_ascii=False))
            invalidate_prices_cache()
            notify_price_drops_now()
            _json_response(self, {"ok": True, "message": f"✅ Акція «{name}» -{pct}% активована!"}); return

        if path == "/api/admin/cancel-sale":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            db_exec("DELETE FROM settings WHERE key='active_sale'")
            invalidate_settings_cache("active_sale")
            invalidate_prices_cache()
            _json_response(self, {"ok": True, "message": "Акцію скасовано"}); return

        if path == "/api/admin/user-by-username":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            username_q = (data.get("username") or "").strip().lstrip("@")
            if not username_q:
                _json_response(self, {"ok": False, "error": "Введіть нікнейм"}); return
            found_uid = _admin_lookup_user_id(username_q)
            if not found_uid:
                _json_response(self, {"ok": False, "error": f"Користувача @{username_q} не знайдено в базі"}); return
            _json_response(self, {"ok": True, "user_id": found_uid, "username": username_q}); return

        if path == "/api/admin/broadcast":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            message = str(data.get("message", "")).strip()
            if not message:
                _json_response(self, {"ok": False, "error": "Повідомлення порожнє"}); return
            uids = set()
            for r in db_query("SELECT DISTINCT user_id FROM user_profile"):
                uids.add(r[0])
            for r in db_query("SELECT DISTINCT chat_id FROM orders WHERE chat_id IS NOT NULL"):
                uids.add(r[0])
            sent = 0
            for chat_id in uids:
                try:
                    _send_tg_message(chat_id, message)
                    sent += 1
                except: pass
            _json_response(self, {"ok": True, "message": f"Розсилку надіслано. Отримали: {sent}"}); return

        if path == "/api/checkin":
            if _reject_hidden_service(self, "checkin"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            result = growth_features.perform_checkin(user_id)
            invalidate_user_read_cache(user_id, "profile")
            _json_response(self, result); return

        if path == "/api/referral-withdraw":
            if _reject_hidden_service(self, "referral"):
                return
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            if user_id and not _rl_allow(f"refwd:{user_id}", 5, 60):
                _json_response(self, {"ok": False, "error": "Забагато запитів. Зачекайте хвилину."}, 429); return
            result = growth_features.request_referral_withdraw(
                user_id,
                data.get("card_number"),
                amount_uah=data.get("amount_uah"),
                username=str(data.get("username") or ""),
            )
            if result.get("ok"):
                invalidate_user_read_cache(user_id, "referral-stats", "profile")
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/points-quote":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            total = _parse_int(data.get("amount"), 0) or 0
            quote = growth_features.points_discount_quote(user_id, total, data.get("points_to_spend", 0))
            quote["ok"] = True
            _json_response(self, quote); return

        if path == "/api/admin/push/test":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            session = _admin_sessions.get(pwd) or (0, 0)
            result = growth_features.send_test_push(
                session[0],
                str(data.get("message", "")),
                attach_shop_button=bool(data.get("attach_shop_button")),
            )
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/push/send":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            if not data.get("confirm"):
                _json_response(self, {"ok": False, "error": "Потрібне підтвердження розсилки"}, 400); return
            session = _admin_sessions.get(pwd) or (0, 0)
            wait = bool(data.get("wait")) or os.environ.get("GROWTH_SYNC_BROADCAST") == "1"
            result = growth_features.start_broadcast(
                str(data.get("message", "")),
                attach_shop_button=bool(data.get("attach_shop_button")),
                preset=str(data.get("preset", "") or "custom"),
                admin_id=session[0] or MY_ID,
                wait=wait,
                segment=str(data.get("segment") or data.get("audience_segment") or "all"),
                utm_source=str(data.get("utm_source") or data.get("utm") or ""),
            )
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/auto-pricing":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = growth_features.save_auto_pricing_config(data if isinstance(data, dict) else {})
            invalidate_prices_cache()
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/newyear":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = customer_features.save_newyear_settings(data if isinstance(data, dict) else {})
            if result.get("ok"):
                result["newyear"] = customer_features.newyear_admin_payload()
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/growth-settings":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = growth_features.save_growth_settings(data if isinstance(data, dict) else {})
            plus = shop_plus.save_settings(data if isinstance(data, dict) else {})
            if result.get("ok") and plus.get("ok"):
                invalidate_prices_cache()
                invalidate_all_read_caches()
                result["settings"] = {**(result.get("settings") or {}), **(plus.get("settings") or {})}
            elif not plus.get("ok"):
                result = plus
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/happy-hour":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            action = str((data or {}).get("action") or "").strip().lower()
            if action in ("stop", "off"):
                result = shop_plus.stop_happy_hour()
            else:
                result = shop_plus.start_happy_hour((data or {}).get("pct"), (data or {}).get("hours"))
                if result.get("ok"):
                    try:
                        result["announce"] = shop_plus.announce_happy_hour(result.get("happy_hour"))
                    except Exception as announce_exc:
                        logging.warning(f"happy hour announce failed: {announce_exc}")
                        result["announce"] = {"ok": False, "error": str(announce_exc)}
            invalidate_prices_cache()
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/vip":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            target = resolve_message_target((data or {}).get("user_id") or (data or {}).get("target"))
            action = str((data or {}).get("action") or "grant").strip().lower()
            if action in ("revoke", "remove"):
                result = shop_plus.revoke_vip(target)
            else:
                result = shop_plus.grant_vip(target, (data or {}).get("tier"), (data or {}).get("days"), source="admin")
            if result.get("ok") and target:
                invalidate_user_read_cache(target)
                invalidate_global_read_cache()
                shop_plus.invalidate_settings_derived_caches()
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/leaderboard-rewards":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = shop_plus.issue_monthly_top_coupons((data or {}).get("month"))
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/channel-post":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            kind = str((data or {}).get("kind") or "order").strip().lower()
            if kind in ("custom", "compose", "admin"):
                photo_bytes = None
                raw_photo = (data or {}).get("photo_b64") or (data or {}).get("photo_image") or ""
                if raw_photo:
                    try:
                        blob = str(raw_photo)
                        if "," in blob and blob.strip().lower().startswith("data:"):
                            blob = blob.split(",", 1)[1]
                        photo_bytes = base64.b64decode(blob)
                    except Exception:
                        _json_response(self, {"ok": False, "error": "Невірний формат фото"}, 400); return
                    if not photo_bytes:
                        _json_response(self, {"ok": False, "error": "Порожній файл фото"}, 400); return
                    if len(photo_bytes) > MAX_CHANNEL_PHOTO_BYTES:
                        _json_response(self, {"ok": False, "error": "Фото завелике. Максимум 6 МБ"}, 400); return
                    if not _detect_image_mime(photo_bytes):
                        _json_response(self, {"ok": False, "error": "Можна додати лише зображення (JPG, PNG, WEBP або GIF)"}, 400); return
                result = shop_plus.publish_custom_channel_post(
                    (data or {}).get("text") or (data or {}).get("message") or "",
                    button_mode=(data or {}).get("button_mode") or (data or {}).get("button") or "none",
                    target=(data or {}).get("target") or (data or {}).get("start_param") or "",
                    button_text=(data or {}).get("button_text") or "",
                    photo_url=(data or {}).get("photo_url") or "",
                    photo_bytes=photo_bytes,
                )
            elif kind == "review":
                result = shop_plus.publish_five_star_review((data or {}).get("order_id"), (data or {}).get("text") or "")
            else:
                result = shop_plus.publish_completed_order((data or {}).get("order_id"))
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/referral-withdraw":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            withdraw_id = _parse_int(data.get("id") or data.get("withdraw_id"), 0) or 0
            action = str(data.get("action") or "").strip().lower()
            session = _admin_sessions.get(pwd) if pwd else None
            admin_id = int(session[0]) if session and session[0] else MY_ID
            if action in ("paid", "approve", "complete"):
                result = growth_features.complete_referral_withdraw(admin_id, withdraw_id)
            elif action in ("reject", "rejected"):
                result = growth_features.reject_referral_withdraw(admin_id, withdraw_id)
            else:
                result = {"ok": False, "error": "Невідома дія"}
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/message-user":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            raw_target = data.get("target")
            if raw_target in (None, ""):
                raw_target = data.get("username")
            if raw_target in (None, ""):
                raw_target = data.get("user_id")
            text = str(data.get("text", "") or "")
            order_id = str(data.get("order_id", "") or "").strip()
            raw_target_text = str(raw_target if raw_target is not None else "").strip()
            user_id = resolve_message_target(raw_target)
            if user_id <= 0:
                looks_numeric = bool(
                    _NUMERIC_DM_TARGET_RE.fullmatch(raw_target_text)
                    or (
                        raw_target_text.startswith("@")
                        and _NUMERIC_DM_TARGET_RE.fullmatch(raw_target_text[1:].strip())
                    )
                )
                if raw_target_text and not looks_numeric:
                    _json_response(self, {"ok": False, "error": username_not_found_error(raw_target_text)}, 400); return
                _json_response(self, {"ok": False, "error": "Невірний user_id"}, 400); return
            if not text.strip():
                _json_response(self, {"ok": False, "error": "Текст повідомлення порожній"}, 400); return
            if len(text.strip()) > 3500:
                _json_response(self, {"ok": False, "error": "Текст повідомлення задовгий"}, 400); return
            result = growth_features.message_customer(user_id, text, order_id or None)
            if result.get("ok"):
                resolved_username = _admin_username_for_user(user_id)
                if resolved_username:
                    result["username"] = resolved_username
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/saved-players":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            result = growth_features.save_player_id(user_id, data.get("player_id"), data.get("label"))
            if result.get("ok"):
                invalidate_user_read_cache(user_id, "saved-players")
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path in ("/api/saved-players/delete", "/api/saved-players/remove"):
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            result = growth_features.delete_saved_player(user_id, data.get("player_id"), data.get("id"))
            if result.get("ok"):
                invalidate_user_read_cache(user_id, "saved-players")
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/price-alerts/toggle":
            user_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            result = growth_features.toggle_price_alert(user_id, data.get("alert_type"), data.get("pack_key"))
            if result.get("ok"):
                invalidate_user_read_cache(user_id, "price-alerts")
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/notify-new-rp":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            result = growth_features.notify_new_rp_subscribers(data.get("text") or data.get("message"))
            _json_response(self, result, 200 if result.get("ok") else 400); return

        if path == "/api/admin/receipt":
            pwd = _admin_token_from_request(self)
            _ok_adm, _err_adm = is_trusted_admin_post(ip, pwd)
            if not _ok_adm:
                _json_response(self, {"ok": False, "error": _err_adm}, 403); return
            receipt_id = str(data.get("receipt_id") or "").strip()
            if not receipt_id:
                _json_response(self, {"ok": False, "error": "receipt_id required"}, 400); return
            mime, image_b64 = _load_receipt_admin(receipt_id)
            if not image_b64:
                _json_response(self, {"ok": False, "error": "Квитанцію не знайдено"}, 404); return
            _json_response(self, {"ok": True, "data_url": f"data:{mime};base64,{image_b64}"}); return

        if path == "/api/verify-payment":
            caller_id, _auth_err = _require_webapp_user(self, data=data)
            if _auth_err:
                _reject_user_auth(self, _auth_err); return
            order_id = str(data.get("order_id", "")).strip()
            if not order_id:
                _json_response(self, {"ok": False, "error": "Відсутній order_id"}); return
            res = db_query_one("SELECT pack, player_id, amount, status, chat_id, payment_card_id, payment_bank, payment_method, payment, created_at FROM orders WHERE id=?", (order_id,))
            if not res:
                _json_response(self, {"ok": False, "error": "Замовлення не знайдено"}); return
            if not _order_belongs_to(res[4], caller_id):
                logging.warning(f"[SECURITY] verify-payment ownership mismatch: caller={caller_id} order={order_id}")
                _json_response(self, {"ok": False, "error": "Це замовлення належить іншому користувачу"}, 403); return
            pack, player_id, amount_str, status, chat_id = res[:5]
            payment_card_id = str((res[5] if len(res) > 5 else "") or "").strip()
            payment_bank = str((res[6] if len(res) > 6 else "") or "").strip()
            payment_method = res[7] if len(res) > 7 else None
            if str(payment_method or "").strip().lower() in ("crypto_gram", "crypto_usdt_ton"):
                if caller_id and not _rl_allow(f"cryptoverify:{caller_id}", 6, 60):
                    _json_response(self, {"ok": False, "verified": False, "error": "Забагато перевірок. Зачекайте хвилину."}, 429); return
                _json_response(self, verify_crypto_order(order_id, via="Mini App")); return
            payment_kind = res[8] if len(res) > 8 else None
            if status != "pending":
                _json_response(self, {"ok": True, "verified": True, "message": "Замовлення вже оброблено", "status": status}); return
            if (payment_card_id and payment_card_id != "monobank") or (payment_bank and not _is_monobank_name(payment_bank)):
                _json_response(self, {"ok": True, "verified": False, "message": "Для цієї картки оплату перевіряє адмін за квитанцією"}); return
            try:
                amount_uah = float(amount_str) if amount_str else 0
            except (ValueError, TypeError):
                amount_uah = 0
            parsed_amount = _parse_order_amount_uah(amount_str)
            if str(payment_kind or "").strip().lower() == "bonus" or not _order_is_monobank_payable(payment_card_id, payment_bank, payment_method):
                _json_response(self, {"ok": True, "verified": False, "message": "Це замовлення не оплачується через Monobank — його перевіряє адмін"}); return
            if parsed_amount is None or parsed_amount <= 0 or amount_uah <= 0:
                _json_response(self, {"ok": True, "verified": False, "message": "Це замовлення без оплати — його перевіряє адмін"}); return
            competitors = _monobank_amount_competitors(order_id, parsed_amount, chat_id)
            if competitors:
                logging.warning(f"[SECURITY] verify-payment ambiguous amount for order={order_id}: competitors={[c[0] for c in competitors]}")
                _notify_admin_monobank_ambiguous(parsed_amount, [order_id] + [c[0] for c in competitors], "Mini App", checked_order_id=order_id)
                _json_response(self, {"ok": True, "verified": False, "manual_review": True,
                                      "message": "Замовлення передано адміну на ручну перевірку оплати. Зачекайте, будь ласка."}); return
            result = _ps_verify_and_deliver(
                order_id=order_id, pack=pack, player_id=player_id,
                amount_uah=amount_uah, chat_id=chat_id or 0, bot_token=TOKEN,
            )
            verified = result.get("verified", False)
            if verified:
                fc_order_id = result.get("fazercards_order_id")
                fc_status = result.get("fazercards_status")
                mono_tx_id = result.get("monobank_tx_id")
                db_exec(
                    "UPDATE orders SET payment_verified=1, monobank_tx_id=?, fazercards_order_id=?, fazercards_status=? WHERE id=?",
                    (mono_tx_id or "", fc_order_id or "", fc_status or "", order_id)
                )
                if fc_order_id:
                    db_exec("UPDATE orders SET auto_delivered=1, status='processing' WHERE id=?", (order_id,))
                fragment_delivery.maybe_schedule_for_paid_order(order_id)
                gift_issue = None
                try:
                    gift_issue = gift_certificates.on_payment_confirmed(order_id)
                except Exception as gift_exc:
                    logging.warning("gift cert issue after Mini App verify failed: %s", gift_exc)
                _send_tg_message(chat_id, result.get("message", "✅ Оплата підтверджена!"), parse_mode="HTML")
                _send_tg_message(MY_ID,
                    f"🤖 АВТО-ВИДАЧА (Mini App)\n🆔 {order_id}\n📦 {pack}\n🎮 {player_id}\n💵 {amount_str} грн\n"
                    f"✅ Monobank: {mono_tx_id}\n📦 FazerCards: {fc_order_id or 'ручна'} ({fc_status or ''})")
                verify_payload = {"ok": True, "verified": True, "message": result.get("message"),
                                      "fazercards_order_id": fc_order_id, "status": "processing" if fc_order_id else "verified"}
                if gift_issue and gift_issue.get("code"):
                    verify_payload["gift_code"] = gift_issue.get("code")
                    verify_payload["gift_certificate"] = gift_issue.get("certificate")
                _json_response(self, verify_payload); return
            else:
                _json_response(self, {"ok": True, "verified": False, "message": result.get("message")}); return

        if path == "/webhooks/monobank":
            logging.info(f"Monobank webhook received from {ip}")
            try:
                stmt = data.get("data", {}).get("statementItem", data.get("data", {}))
                if not stmt:
                    _json_response(self, {"status": "ok"}); return
                amount = stmt.get("amount", 0)
                tx_id = stmt.get("id", "")
                if amount <= 0:
                    _json_response(self, {"status": "ok"}); return
                amount_uah = amount / 100.0
                logging.info(f"Monobank webhook: tx={tx_id} amount={amount_uah:.2f} UAH")
                # Never match by text substring (a 100 UAH payment must not pick a 1000 UAH order):
                # compare the order's OWN stored numeric amount, and only for Monobank-payable orders.
                pending_rows = db_query(
                    "SELECT id, pack, player_id, chat_id, amount, payment_card_id, payment_bank, payment_method, created_at, payment "
                    "FROM orders WHERE status='pending' ORDER BY created_at ASC, id ASC"
                )
                candidates = _select_monobank_webhook_candidates(pending_rows, amount_uah)
                decision, pending = _monobank_webhook_decision(candidates)
                if decision == "none":
                    logging.info(f"No pending orders matching {amount_uah:.2f} UAH")
                    _json_response(self, {"status": "ok"}); return
                if decision == "ambiguous":
                    # Several active pending orders match this amount: never guess (oldest-first
                    # would let someone hijack another buyer's transfer). Hold for admin review.
                    ids = [c[0] for c in pending]
                    logging.warning(f"[SECURITY] Monobank webhook ambiguous amount {amount_uah:.2f} UAH: orders={ids}")
                    _notify_admin_monobank_ambiguous(amount_uah, ids, "Webhook")
                    _json_response(self, {"status": "ok"}); return
                for oid, pck, pid, chid, order_amount_uah, _created in pending:
                    result = _ps_verify_and_deliver(
                        order_id=oid, pack=pck, player_id=pid,
                        amount_uah=order_amount_uah, chat_id=chid or 0, bot_token=TOKEN,
                    )
                    if result.get("verified"):
                        fc_id = result.get("fazercards_order_id", "")
                        fc_st = result.get("fazercards_status", "")
                        mono_tx = result.get("monobank_tx_id", "")
                        db_exec(
                            "UPDATE orders SET payment_verified=1, monobank_tx_id=?, fazercards_order_id=?, fazercards_status=? WHERE id=?",
                            (mono_tx, fc_id, fc_st, oid)
                        )
                        if fc_id:
                            db_exec("UPDATE orders SET auto_delivered=1, status='processing' WHERE id=?", (oid,))
                        fragment_delivery.maybe_schedule_for_paid_order(oid)
                        try:
                            gift_certificates.on_payment_confirmed(oid)
                        except Exception as gift_exc:
                            logging.warning("gift cert issue after webhook failed: %s", gift_exc)
                        _send_tg_message(chid, result.get("message", "✅ Оплата підтверджена!"), parse_mode="HTML")
                        _send_tg_message(MY_ID,
                            f"🤖 АВТО-ВИДАЧА (Webhook)\n🆔 {oid}\n📦 {pck}\n🎮 {pid}\n💵 {amount_uah:.0f} грн\n"
                            f"✅ Monobank: {mono_tx}\n📦 FazerCards: {fc_id or 'ручна'} ({fc_st})")
                        break
            except Exception as e:
                logging.error(f"Monobank webhook error: {e}", exc_info=True)
            _json_response(self, {"status": "ok"}); return

        if path == "/webhooks/fazercards":
            fc_sig = self.headers.get("X-Webhook-Signature", "")
            fc_event = self.headers.get("X-Webhook-Event", "unknown")
            logging.info(f"FazerCards webhook: event={fc_event} from {ip}")
            secret = str(payment_service.FAZERCARDS_WEBHOOK_SECRET or "").strip()
            if not secret:
                logging.error("FazerCards webhook rejected: FAZERCARDS_WEBHOOK_SECRET is not set (fail closed)")
                _json_response(self, {"ok": False, "error": "Webhook signature verification is not configured"}, 403); return
            if not _verify_fc_webhook(body, fc_sig, secret):
                logging.error("FazerCards webhook: INVALID SIGNATURE")
                _json_response(self, {"ok": False, "error": "Invalid signature"}, 401); return
            try:
                event_data = data.get("data", {}) if isinstance(data.get("data", {}), dict) else {}
                fc_order_id = str(event_data.get("order_id") or event_data.get("id") or "").strip()
                order_status = str(event_data.get("status", "") or "").strip()
                if not fc_order_id:
                    _json_response(self, {"status": "ok"}); return
                logging.info(f"FazerCards webhook: order={fc_order_id} status={order_status}")
                # FazerCards sends its own order id, which we store in orders.fazercards_order_id.
                # Exact match only (the old LIKE '%id%' could hit a different order).
                row = db_query_one(
                    "SELECT id, chat_id, pack, player_id, amount FROM orders WHERE fazercards_order_id=?",
                    (fc_order_id,)
                )
                if not row:
                    logging.warning(f"FazerCards webhook: order {fc_order_id} not found in DB")
                    _json_response(self, {"status": "ok"}); return
                oid, chid, pck, pid, amt = row
                db_exec("UPDATE orders SET fazercards_status=? WHERE id=?", (order_status, oid))
                if order_status == "completed":
                    db_exec("UPDATE orders SET status='done', completed_at=? WHERE id=?", (created_at_now(), oid))
                    done_msg = i18n.tu(chid, "order_done", pack=pck)
                    _send_tg_message(chid, done_msg)
                    _send_tg_message(MY_ID, f"✅ АВТО-ВИДАЧА ЗАВЕРШЕНА\n🆔 {oid}\n📦 {pck}\n🎮 {pid}\n💵 {amt} грн\n📦 FazerCards: {fc_order_id}")
                    check_achievements(chid)
                elif order_status == "failed":
                    err = event_data.get("error", "FazerCards order failed")
                    db_exec("UPDATE orders SET status='failed' WHERE id=?", (oid,))
                    _send_tg_message(chid, f"⚠️ Сталася помилка при нарахуванні UC. Адмін перевірить та допоможе.\nПомилка: {err}")
                    _send_tg_message(MY_ID, f"❌ ПОМИЛКА ВИДАЧІ\n🆔 {oid}\n📦 {pck}\n📦 FC: {fc_order_id}\nПомилка: {err}")
                elif order_status == "refund":
                    db_exec("UPDATE orders SET status='failed' WHERE id=?", (oid,))
                    _send_tg_message(chid, "⚠️ Замовлення відмінено (повернення коштів). Зверніться в підтримку.")
                    _send_tg_message(MY_ID, f"⚠️ REFUND\n🆔 {oid}\n📦 {pck}\n📦 FC: {fc_order_id}")
            except Exception as e:
                logging.error(f"FazerCards webhook error: {e}", exc_info=True)
            _json_response(self, {"status": "ok"}); return

        if path.startswith("/api/"):
            _json_response(self, {"ok": False, "error": "Невідомий метод API"}, 404); return
        self.send_response(404); self.end_headers()

    def log_message(self, format, *args):
        return


def start_policy_server():
    port = int(os.environ.get("PORT", 5000))
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("0.0.0.0", port), PolicyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info(f"Веб-сервер запущено на порту {port}")
    growth_features.start_background_jobs()
    shop_plus.start_background_jobs()


def _db_backup_worker():
    if USE_POSTGRES:
        logging.info("Автобекап БД: PostgreSQL — SQLite-бэкап вимкнено (використовуй Railway snapshots або pg_dump).")
        return
    backup_dir = os.path.join(os.path.dirname(DB_PATH), "backup")
    os.makedirs(backup_dir, exist_ok=True)
    while True:
        try:
            import shutil
            ts = datetime.now().strftime("%Y%m%d_%H%M")
            dst = os.path.join(backup_dir, f"bot_{ts}.db")
            with db_lock:
                src_conn = sqlite3.connect(DB_PATH)
                bck_conn = sqlite3.connect(dst)
                src_conn.backup(bck_conn)
                bck_conn.close()
                src_conn.close()
            files = sorted(
                [f for f in os.listdir(backup_dir) if f.endswith(".db")],
                reverse=True
            )
            for old in files[48:]:
                try: os.remove(os.path.join(backup_dir, old))
                except: pass
            logging.info(f"DB backup: {dst}")
        except Exception as e:
            logging.warning(f"DB backup error: {e}")
        import time; time.sleep(1800)


def start_db_backup():
    threading.Thread(target=_db_backup_worker, daemon=True).start()
    logging.info("Автобекап БД запущено (кожні 30 хв)")


def _get_webhook_base_url():
    webapp_url = os.environ.get("WEBAPP_URL", "").strip()
    if webapp_url:
        try:
            from urllib.parse import urlparse
            parsed = urlparse(webapp_url)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}"
        except Exception:
            pass
    domain = _get_domain()
    if not domain:
        return None
    return f"https://{domain}"


def start_payment_webhooks():
    def _worker():
        import time as _t
        _t.sleep(5)
        base = _get_webhook_base_url()
        if not base:
            logging.warning("Webhook registration skipped: no public domain configured")
            return
        mono_token = os.environ.get("MONOBANK_TOKEN", "")
        if mono_token:
            webhook_url = f"{base}/webhooks/monobank"
            try:
                result = _monobank_client.register_webhook(webhook_url)
                logging.info(f"Monobank webhook registered: {webhook_url} -> {result}")
            except Exception as e:
                logging.warning(f"Monobank webhook registration failed: {e}")
        else:
            logging.info("Monobank token not set — webhook registration skipped")
        fc_key = os.environ.get("FAZERCARDS_API_KEY", "")
        if fc_key:
            fc_webhook_url = f"{base}/webhooks/fazercards"
            try:
                result = _fazercards_client.set_webhook(fc_webhook_url, enabled=True)
                logging.info(f"FazerCards webhook registered: {fc_webhook_url} -> {result}")
            except Exception as e:
                logging.warning(f"FazerCards webhook registration failed: {e}")
        else:
            logging.info("FazerCards API key not set — webhook registration skipped")

    threading.Thread(target=_worker, daemon=True).start()


def _fazercards_poller_worker():
    import time as _t
    while True:
        try:
            rows = db_query(
                "SELECT id, fazercards_order_id, chat_id, pack, player_id, amount "
                "FROM orders WHERE status='processing' AND fazercards_order_id != '' "
                "AND fazercards_order_id IS NOT NULL"
            )
            for oid, fc_oid, chid, pck, pid, amt in rows:
                try:
                    fc_data = _fazercards_client.get_order(fc_oid)
                    fc_status = fc_data.get("status", "")
                    if not fc_status:
                        continue
                    db_exec("UPDATE orders SET fazercards_status=? WHERE id=?", (fc_status, oid))
                    if fc_status == "completed":
                        db_exec("UPDATE orders SET status='done', completed_at=? WHERE id=?",
                                (created_at_now(), oid))
                        _send_tg_message(chid, i18n.tu(chid, "order_done", pack=pck))
                        _send_tg_message(MY_ID,
                            f"✅ АВТО-ВИДАЧА ЗАВЕРШЕНА (poller)\n🆔 {oid}\n📦 {pck}\n"
                            f"🎮 {pid}\n💵 {amt} грн\n📦 FazerCards: {fc_oid}")
                        check_achievements(chid)
                        logging.info(f"FazerCards poller: order {oid} completed")
                    elif fc_status in ("failed", "refund", "cancelled"):
                        err = fc_data.get("error", f"FazerCards status: {fc_status}")
                        db_exec("UPDATE orders SET status='failed' WHERE id=?", (oid,))
                        _send_tg_message(chid,
                            f"⚠️ Сталася помилка при нарахуванні UC.\n"
                            f"Адмін перевірить та допоможе.\nПомилка: {err}")
                        _send_tg_message(MY_ID,
                            f"❌ ПОМИЛКА ВИДАЧІ (poller)\n🆔 {oid}\n📦 {pck}\n"
                            f"📦 FC: {fc_oid}\nСтатус: {fc_status}\nПомилка: {err}")
                        logging.warning(f"FazerCards poller: order {oid} {fc_status}")
                except Exception as e:
                    logging.debug(f"FazerCards poller: error checking {fc_oid}: {e}")
        except Exception as e:
            logging.warning(f"FazerCards poller error: {e}")
        _t.sleep(60)


def start_fazercards_poller():
    fc_key = os.environ.get("FAZERCARDS_API_KEY", "")
    if not fc_key:
        logging.info("FazerCards poller not started (no API key)")
        return
    threading.Thread(target=_fazercards_poller_worker, daemon=True).start()
    logging.info("FazerCards poller запущено (кожні 60 сек)")


_monobank_claim_lock = threading.Lock()


def _monobank_used_tx_ids(order_id):
    """Tx ids already bound to OTHER orders (this order may re-use its own claim)."""
    rows = db_query(
        "SELECT monobank_tx_id FROM orders WHERE monobank_tx_id IS NOT NULL AND monobank_tx_id != '' AND id != ?",
        (str(order_id),),
    )
    return {str(r[0]).strip() for r in rows or [] if str(r[0] or "").strip()}


def _claim_monobank_tx(order_id, tx_id) -> bool:
    """Atomically bind a Monobank tx to one order. False if another order owns it."""
    order_id = str(order_id or "").strip()
    tx_id = str(tx_id or "").strip()
    if not order_id or not tx_id:
        return False
    with _monobank_claim_lock:
        try:
            cur = db_exec(
                "UPDATE orders SET monobank_tx_id=? WHERE id=? "
                "AND (monobank_tx_id IS NULL OR monobank_tx_id='' OR monobank_tx_id=?) "
                "AND NOT EXISTS (SELECT 1 FROM orders WHERE monobank_tx_id=? AND id<>?)",
                (tx_id, order_id, tx_id, tx_id, order_id),
            )
        except Exception as exc:
            # Unique index violation (concurrent claim) or DB error: refuse.
            logging.warning(f"Monobank tx claim rejected for order {order_id}: {exc}")
            return False
        if _exec_rowcount(cur) != 1:
            return False
        owner = db_query("SELECT id FROM orders WHERE monobank_tx_id=?", (tx_id,))
        return len(owner or []) == 1 and str(owner[0][0]) == order_id


payment_service.set_monobank_dedup_hooks(_monobank_used_tx_ids, _claim_monobank_tx)



# ── Automatic on-chain verification of incoming crypto payments (GRAM / USDT TON) ──
_crypto_claim_lock = threading.Lock()
_crypto_poller_started = False
CRYPTO_POLL_INTERVAL_SEC = 10


def _crypto_order_row(order_id):
    row = db_query_one(
        "SELECT id, pack, player_id, amount, status, chat_id, payment_method, crypto_currency, crypto_amount, "
        "crypto_wallet_address, crypto_memo, crypto_tx_hash, COALESCE(payment_verified,0), created_at "
        "FROM orders WHERE id=?",
        (str(order_id),),
    )
    if not row:
        return None
    return {
        "id": row[0], "pack": row[1], "player_id": row[2], "amount": row[3], "status": row[4],
        "chat_id": row[5], "payment_method": row[6] or "", "crypto_currency": row[7] or "",
        "crypto_amount": row[8] or "", "crypto_wallet_address": row[9] or "", "crypto_memo": row[10] or "",
        "crypto_tx_hash": row[11] or "", "payment_verified": int(row[12] or 0), "created_at": row[13],
    }


def _is_crypto_order(order):
    return bool(order) and str(order.get("payment_method") or "").startswith("crypto_")


def _claim_crypto_payment(order_id, tx_hash, currency, amount) -> bool:
    """Atomically bind one on-chain tx to one unpaid pending order."""
    order_id = str(order_id or "").strip()
    tx_hash = str(tx_hash or "").strip().lower()
    if not order_id or not tx_hash:
        return False
    with _crypto_claim_lock:
        try:
            if db_query_one("SELECT order_id FROM crypto_verified_txs WHERE tx_hash=?", (tx_hash,)):
                return False  # replay: this transfer already paid an order
            if db_query_one("SELECT tx_hash FROM crypto_verified_txs WHERE order_id=?", (order_id,)):
                return False
            db_exec(
                "INSERT INTO crypto_verified_txs (tx_hash, order_id, currency, amount, verified_at) VALUES (?,?,?,?,?)",
                (tx_hash, order_id, str(currency or ""), str(amount or ""), created_at_now()),
            )
        except Exception as exc:
            logging.warning("crypto tx claim rejected for order %s: %s", order_id, exc)
            return False
        owner = db_query_one("SELECT order_id FROM crypto_verified_txs WHERE tx_hash=?", (tx_hash,))
        if not owner or str(owner[0]) != order_id:
            return False
        try:
            cur = db_exec(
                "UPDATE orders SET payment_verified=1, crypto_tx_hash=? WHERE id=? "
                "AND COALESCE(payment_verified,0)=0 AND status IN ('pending','waiting')",
                (tx_hash, order_id),
            )
        except Exception as exc:
            logging.warning("crypto order update failed for %s: %s", order_id, exc)
            cur = None
        if cur is None or _exec_rowcount(cur) != 1:
            try:
                db_exec("DELETE FROM crypto_verified_txs WHERE tx_hash=? AND order_id=?", (tx_hash, order_id))
            except Exception:
                pass
            return False
        return True


def _confirm_crypto_order(order, transfer, via=""):
    """Claim the transfer for the order and trigger delivery + notifications once."""
    order_id = str(order["id"])
    if not _claim_crypto_payment(order_id, transfer.get("tx_hash"), order.get("crypto_currency"), order.get("crypto_amount")):
        return False
    try:
        fragment_delivery.maybe_schedule_for_paid_order(order_id)
    except Exception as exc:
        logging.warning("fragment schedule after crypto payment failed for %s: %s", order_id, exc)
    try:
        gift_certificates.on_payment_confirmed(order_id)
    except Exception as exc:
        logging.warning("gift cert issue after crypto payment failed for %s: %s", order_id, exc)
    unit = "GRAM" if str(order.get("crypto_currency")).upper() == "GRAM" else "USDT"
    try:
        _send_tg_message(order.get("chat_id"), "✅ Оплата підтверджена!")
    except Exception:
        pass
    try:
        _send_tg_message(
            MY_ID,
            f"🤖 АВТО-ПЕРЕВІРКА КРИПТИ{(' (' + via + ')') if via else ''}\n🆔 {order_id}\n📦 {order.get('pack')}\n"
            f"📲 {order.get('player_id')}\n💎 {order.get('crypto_amount')} {unit}\n🔗 TX: {transfer.get('tx_hash')}",
        )
    except Exception:
        pass
    logging.info("crypto payment auto-verified order=%s tx=%s", order_id, transfer.get("tx_hash"))
    return True


def verify_crypto_order(order_id, via="Mini App", transfers=None):
    """Check one crypto order on-chain. Returns dict for API responses."""
    order = _crypto_order_row(order_id)
    if not order or not _is_crypto_order(order):
        return {"ok": False, "verified": False, "message": "Це не крипто-замовлення"}
    if order["payment_verified"] or str(order["status"]) != "pending":
        return {"ok": True, "verified": True, "message": "Оплату вже підтверджено" if order["payment_verified"] else "Замовлення вже оброблено", "status": order["status"]}
    eligible, _reason = crypto_verifier.order_eligible(order)
    if not eligible:
        return {"ok": True, "verified": False, "manual_review": True,
                "message": "Це замовлення перевірить адмін за квитанцією."}
    if transfers is None:
        try:
            transfers, _src = crypto_verifier.fetch_incoming(order["crypto_wallet_address"], order["crypto_currency"])
        except Exception as exc:
            logging.warning("crypto verify fetch failed for %s: %s", order_id, exc)
            return {"ok": True, "verified": False,
                    "message": "Не вдалося перевірити блокчейн зараз. Спробуйте ще раз за хвилину."}
    match = crypto_verifier.find_matching_transfer(order, transfers)
    if not match:
        return {"ok": True, "verified": False,
                "message": "Оплату поки не знайдено. Переконайтесь, що вказали коментар (Memo) і точну суму, та спробуйте за хвилину."}
    if _confirm_crypto_order(order, match, via=via):
        return {"ok": True, "verified": True, "message": "✅ Оплата підтверджена! Замовлення передано на автовидачу."}
    fresh = _crypto_order_row(order_id)
    if fresh and fresh["payment_verified"]:
        return {"ok": True, "verified": True, "message": "✅ Оплата вже підтверджена."}
    return {"ok": True, "verified": False, "manual_review": True,
            "message": "Цей переказ уже використано для іншого замовлення. Адмін перевірить оплату."}


def _pending_crypto_orders():
    since = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db_query(
        "SELECT id FROM orders WHERE payment_method IN ('crypto_gram','crypto_usdt_ton') "
        "AND COALESCE(payment_verified,0)=0 AND status='pending' AND created_at >= ? ORDER BY created_at ASC",
        (since,),
    )
    orders = []
    for r in rows or []:
        o = _crypto_order_row(r[0])
        if o and crypto_verifier.order_eligible(o)[0]:
            orders.append(o)
    return orders


def poll_pending_crypto_orders_once():
    """One background pass. Zero HTTP calls when there are no open crypto orders."""
    orders = _pending_crypto_orders()
    if not orders:
        return {"orders": 0, "fetches": 0, "confirmed": 0}
    groups = {}
    for o in orders:
        key = (crypto_verifier._b64_addr_key(o["crypto_wallet_address"]), str(o["crypto_currency"]).upper())
        groups.setdefault(key, []).append(o)
    fetches = 0
    confirmed = 0
    for (_wallet_key, currency), group in groups.items():
        try:
            transfers, _src = crypto_verifier.fetch_incoming(group[0]["crypto_wallet_address"], currency)
            fetches += 1
        except Exception as exc:
            fetches += 1
            logging.warning("crypto poller fetch failed (%s): %s", currency, exc)
            continue
        for o in group:
            try:
                match = crypto_verifier.find_matching_transfer(o, transfers)
                if match and _confirm_crypto_order(o, match, via="фон"):
                    confirmed += 1
            except Exception as exc:
                logging.warning("crypto poller verify failed for %s: %s", o.get("id"), exc)
    return {"orders": len(orders), "fetches": fetches, "groups": len(groups), "confirmed": confirmed}


def _crypto_poller_worker():
    while True:
        try:
            poll_pending_crypto_orders_once()
        except Exception as exc:
            logging.warning("crypto poller error: %s", exc)
        time.sleep(CRYPTO_POLL_INTERVAL_SEC)


def start_crypto_poller():
    global _crypto_poller_started
    if _crypto_poller_started or os.environ.get("DISABLE_BOT") == "1":
        return
    _crypto_poller_started = True
    threading.Thread(target=_crypto_poller_worker, daemon=True, name="crypto-payment-poller").start()
    logging.info("Crypto payment poller started (every %s sec)", CRYPTO_POLL_INTERVAL_SEC)


def _order_belongs_to(chat_id, caller_id) -> bool:
    try:
        caller = int(caller_id or 0)
    except (TypeError, ValueError):
        return False
    if not caller:
        return False
    if is_admin(caller):
        return True
    try:
        return int(chat_id or 0) == caller
    except (TypeError, ValueError):
        return False


def is_admin(uid):
    if uid == MY_ID: return True
    return bool(db_query_one("SELECT id FROM admins WHERE id=?", (uid,)))

def is_trusted_admin(user_id, password):
    cred = str(password or "")
    session = _admin_sessions.get(cred)
    if session:
        s_uid, s_exp = session
        if time.time() < s_exp:
            return _admin_session_user_still_admin(cred, session)
        del _admin_sessions[cred]
    return False

def is_trusted_admin_post(ip: str, password: str) -> tuple:
    return _rl_admin_check(ip, password)

def is_banned(uid):
    return bool(db_query_one("SELECT user_id FROM banned_users WHERE user_id=?", (uid,)))

def _get_domain():
    return (
        os.getenv("BOT_DOMAIN") or
        os.getenv("REPLIT_DEV_DOMAIN") or
        (os.getenv("REPLIT_DOMAINS", "").split(",")[0].strip() or None) or
        os.getenv("RAILWAY_PUBLIC_DOMAIN") or
        os.getenv("RAILWAY_STATIC_URL", "").replace("https://", "").replace("http://", "").strip("/") or
        ""
    )

def get_policy_url():
    domain = _get_domain()
    return f"https://{domain}/policy" if domain else "/policy"

_prices_lock = threading.Lock()
_base_prices_cache = {"at": 0.0, "map": None}
_prices_payload_cache = {"at": 0.0, "payload": None}
_sse_snapshot_lock = threading.Lock()
_sse_snapshot = {"at": 0.0, "online": 0, "mood": None}


def invalidate_prices_cache():
    with _prices_lock:
        _base_prices_cache["map"] = None
        _base_prices_cache["at"] = 0.0
        _prices_payload_cache["payload"] = None
        _prices_payload_cache["at"] = 0.0
    invalidate_global_read_cache()
    invalidate_user_read_cache()
    try:
        shop_plus.invalidate_settings_derived_caches()
    except Exception:
        pass


def compute_base_pack_prices():
    overrides = {}
    try:
        for row in db_query("SELECT pack_name, price FROM price_overrides") or []:
            if row and row[0] is not None:
                overrides[row[0]] = int(row[1])
    except Exception as exc:
        logging.warning(f"price_overrides bulk read failed: {exc}")
    auto_map = {}
    try:
        if growth_features.auto_pricing_enabled():
            auto_map = growth_features.auto_prices_map() or {}
    except Exception as exc:
        logging.warning(f"auto prices bulk read failed: {exc}")
    result = {}
    for pack, base in ALL_PACKS.items():
        if pack in overrides:
            result[pack] = int(overrides[pack])
        elif pack not in GIFT_PACKS and pack in auto_map and auto_map[pack]:
            result[pack] = int(auto_map[pack])
        else:
            result[pack] = int(base)
    return result


def get_cached_base_pack_prices():
    now = time.time()
    with _prices_lock:
        cached = _base_prices_cache["map"]
        if cached is not None and (now - _base_prices_cache["at"]) < PRICES_CACHE_TTL_SEC:
            return cached
    computed = compute_base_pack_prices()
    with _prices_lock:
        _base_prices_cache["map"] = computed
        _base_prices_cache["at"] = time.time()
        return computed


def compute_prices_payload():
    sale = get_active_sale()
    base_prices = get_cached_base_pack_prices()
    result = {}
    for pack, price in base_prices.items():
        if sale:
            cats = sale.get("categories", [])
            if "all" in cats or get_pack_category(pack) in cats:
                pct = int(sale.get("pct", 0))
                if pct > 0:
                    price = max(1, int(price * (100 - pct) // 100))
        result[pack] = shop_plus.apply_happy_hour_price(pack, price)
    return {
        "ok": True,
        "prices": result,
        "sale": sale,
        "paid_wheel_price": get_paid_wheel_price(),
        "happy_hour": shop_plus.get_happy_hour(),
        "fulfillment": shop_plus.get_fulfillment_badge(),
        "catalog": shop_plus.catalog_public_payload(),
    }


def get_cached_prices_payload():
    now = time.time()
    with _prices_lock:
        cached = _prices_payload_cache["payload"]
        if cached is not None and (now - _prices_payload_cache["at"]) < PRICES_CACHE_TTL_SEC:
            return cached
    payload = compute_prices_payload()
    with _prices_lock:
        _prices_payload_cache["payload"] = payload
        _prices_payload_cache["at"] = time.time()
        return payload


def get_all_effective_prices():
    payload = get_cached_prices_payload()
    return dict(payload.get("prices") or {})


def get_sse_shared_snapshot():
    now = time.time()
    with _sse_snapshot_lock:
        if _sse_snapshot["mood"] is not None and (now - _sse_snapshot["at"]) < SSE_SNAPSHOT_TTL_SEC:
            return {"online": _sse_snapshot["online"], "mood": _sse_snapshot["mood"]}
    cutoff = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    count = db_query_one("SELECT COUNT(*) FROM user_profile WHERE last_seen >= ?", (cutoff,))
    mood = get_nezuko_mood()
    online = count[0] if count else 0
    with _sse_snapshot_lock:
        _sse_snapshot["at"] = time.time()
        _sse_snapshot["online"] = online
        _sse_snapshot["mood"] = mood
        return {"online": online, "mood": mood}


def get_pack_price(pack):
    prices = get_cached_base_pack_prices()
    if pack in prices:
        return prices[pack]
    override = db_query_one("SELECT price FROM price_overrides WHERE pack_name=?", (pack,))
    if override:
        return override[0]
    auto_price = growth_features.auto_price_for_pack(pack)
    if auto_price:
        return auto_price
    if pack in ALL_PACKS: return ALL_PACKS[pack]
    if pack in TG_GIFTS: return TG_GIFTS[pack]
    m = re.search(r"(\d+)\s*грн", pack)
    return int(m.group(1)) if m else 0

def get_nezuko_mood() -> dict:
    now = datetime.now()
    hour = now.hour
    today = now.strftime("%Y-%m-%d")
    today_row = db_query_one(
        "SELECT COUNT(*) FROM orders WHERE status='done' AND COALESCE(completed_at, created_at) LIKE ?",
        (f"{today}%",))
    today_count = today_row[0] if today_row else 0
    last_row = db_query_one(
        "SELECT COALESCE(completed_at, created_at) FROM orders WHERE status='done' ORDER BY id DESC LIMIT 1")
    minutes_since = 9999
    if last_row and last_row[0]:
        try:
            last_dt = datetime.strptime(last_row[0][:19], "%Y-%m-%d %H:%M:%S")
            minutes_since = int((now - last_dt).total_seconds() / 60)
        except Exception:
            pass
    if 0 <= hour < 7:
        mood, emoji = "sleepy", "😴"
        text = "Незуко відпочиває... тихенько роби замовлення 🌙"
    elif today_count == 0 and minutes_since > 240:
        mood, emoji = "sad", "😢"
        text = "Незуко сумує... вже давно не було замовлень"
    elif today_count >= 5 or (today_count >= 3 and minutes_since < 30):
        mood, emoji = "excited", "🔥"
        text = f"Незуко в огні! Вже {today_count} замовлень сьогодні 🌸"
    elif today_count >= 2:
        mood, emoji = "happy", "🌸"
        text = f"Незуко щаслива! {today_count} замовлення сьогодні ✨"
    else:
        mood, emoji = "normal", "😊"
        text = "Незуко чекає на твоє замовлення!"
    return {"mood": mood, "emoji": emoji, "text": text, "orders_today": today_count}

def dynamic_label(pack_key: str) -> str:
    current_price = get_effective_price(pack_key)
    updated = re.sub(r'-\s*\d+\s*грн$', f'- {current_price} грн', pack_key)
    return updated

def label_to_pack_key(label: str):
    if not label:
        return None
    text = str(label).strip()
    if text in ALL_PACKS:
        return text
    for key in ALL_PACKS:
        if dynamic_label(key) == text:
            return key
    stripped = strip_pack_display_name(text)
    if stripped in ALL_PACKS:
        return stripped
    matches = [key for key in ALL_PACKS if strip_pack_display_name(key) == stripped]
    if len(matches) == 1:
        return matches[0]
    return None

def calc_best_uc(budget: int) -> tuple:
    uc_packs = []
    for pack_key in PACKS:
        price = get_effective_price(pack_key)
        m = re.search(r'^(\d+)\s*UC', pack_key)
        if m and price > 0:
            uc_packs.append((pack_key, int(m.group(1)), price))
    affordable = [(k, uc, p) for k, uc, p in uc_packs if p <= budget]
    if not affordable:
        return [], budget
    na = len(affordable)
    best_uc = 0
    best_cost = 0
    best_mask = 0
    for mask in range(1, 1 << na):
        t_uc = 0
        t_cost = 0
        for i in range(na):
            if mask & (1 << i):
                t_uc += affordable[i][1]
                t_cost += affordable[i][2]
        if t_cost <= budget and (t_uc > best_uc or (t_uc == best_uc and t_cost < best_cost)):
            best_uc = t_uc
            best_cost = t_cost
            best_mask = mask
    subset = [(affordable[i][0], affordable[i][1], affordable[i][2])
              for i in range(na) if best_mask & (1 << i)]
    subset.sort(key=lambda x: x[1], reverse=True)
    result = [(k, 1, uc, price) for k, uc, price in subset]
    return result, budget - best_cost

def format_calc_result(budget: int, lang: str = "uk") -> str:
    combos, leftover = calc_best_uc(budget)
    if not combos:
        min_price = min(get_effective_price(p) for p in PACKS)
        return i18n.t(lang, "calc_too_small", budget=budget, min_price=min_price)
    total_uc = sum(c[2] for c in combos)
    total_spent = budget - leftover
    ratio = round(total_uc / total_spent, 2) if total_spent else 0
    unit = "UAH" if i18n.normalize_lang(lang) == "en" else "грн"
    lines = [i18n.t(lang, "calc_title", budget=budget)]
    for pack_key, count, uc_total, price_total in combos:
        label = i18n.localize_text(re.sub(r'\s*-\s*\d+\s*грн$', '', pack_key), lang)
        if count == 1:
            lines.append(f"  • {label} — {price_total} {unit}")
        else:
            lines.append(f"  • {label} × {count} — {price_total} {unit}")
    lines.append(i18n.t(lang, "calc_total", uc=total_uc, spent=total_spent))
    if leftover > 0:
        lines.append(i18n.t(lang, "calc_left", left=leftover))
    lines.append(i18n.t(lang, "calc_ratio", ratio=ratio))
    return "\n".join(lines)

def status_text(s, lang=None, user_id=None):
    code = lang or (i18n.get_user_lang(user_id) if user_id else "uk")
    return i18n.status_text(s, code)

def created_at_now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def user_label(username, chat_id=None):
    if username: return f"@{username}"
    return str(chat_id) if chat_id else "Без username"

def _as_int(value, default=0):
    try:
        return int(value or 0)
    except Exception:
        return default


def get_done_sum(today_only=False):
    if today_only:
        today = datetime.now().strftime("%Y-%m-%d")
        row = db_query_one(
            f"SELECT COALESCE(SUM({sql_amount_int('amount')}), 0) FROM orders WHERE status='done' AND COALESCE(completed_at, created_at) LIKE ?",
            (f"{today}%",),
        )
    else:
        row = db_query_one(
            f"SELECT COALESCE(SUM({sql_amount_int('amount')}), 0) FROM orders WHERE status='done'"
        )
    return _as_int(row[0] if row else 0)


def get_admin_stats_payload():
    today = datetime.now().strftime("%Y-%m-%d")
    row = db_query_one(
        f"""
        SELECT
          COALESCE(SUM(CASE WHEN status='done' THEN 1 ELSE 0 END), 0),
          COALESCE(SUM(CASE WHEN status='canceled' THEN 1 ELSE 0 END), 0),
          COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END), 0),
          COALESCE(SUM(CASE WHEN status='done' THEN {sql_amount_int('amount')} ELSE 0 END), 0),
          COALESCE(SUM(CASE WHEN status='done' AND COALESCE(completed_at, created_at) LIKE ? THEN {sql_amount_int('amount')} ELSE 0 END), 0)
        FROM orders
        """,
        (f"{today}%",),
    ) or (0, 0, 0, 0, 0)
    total_users = db_query_one("SELECT COUNT(DISTINCT user_id) FROM user_profile")[0] or 0
    open_tickets = db_query_one("SELECT COUNT(*) FROM tickets WHERE status IN ('open','answered','waiting')")[0]
    return {
        "ok": True,
        "done": _as_int(row[0]),
        "canceled": _as_int(row[1]),
        "pending": _as_int(row[2]),
        "total_sum": _as_int(row[3]),
        "today_sum": _as_int(row[4]),
        "users": total_users,
        "open_tickets": open_tickets,
    }


def get_admin_prices_payload():
    overrides = {}
    try:
        for row in db_query("SELECT pack_name, price FROM price_overrides") or []:
            if row and row[0] is not None:
                overrides[row[0]] = int(row[1])
    except Exception:
        overrides = {}
    auto_on = False
    auto_map = {}
    try:
        auto_on = bool(growth_features.auto_pricing_enabled())
        if auto_on:
            auto_map = growth_features.auto_prices_map() or {}
    except Exception as exc:
        logging.warning(f"admin prices auto map failed: {exc}")
        auto_map = {}
    result = {}
    for pack, base_price in ALL_PACKS.items():
        has_override = pack in overrides
        auto_price = None
        if auto_on and pack in auto_map and auto_map[pack]:
            auto_price = int(auto_map[pack])
        if has_override:
            current = int(overrides[pack])
            source = "manual"
        elif pack not in GIFT_PACKS and auto_price:
            current = auto_price
            source = "auto"
        else:
            current = int(base_price)
            source = "base"
        result[pack] = {
            "current": current,
            "base": base_price,
            "has_manual_override": has_override,
            "source": source,
            "auto_price": auto_price,
        }
    return {"ok": True, "prices": result, "auto_pricing_enabled": auto_on}

def _bonus_row_min_amount_ok(min_amount, order_amount):
    try:
        needed = int(min_amount or 0)
    except (TypeError, ValueError):
        needed = 0
    if needed <= 0:
        return True
    try:
        return float(order_amount or 0) >= needed
    except (TypeError, ValueError):
        return False


def _unused_user_bonus_rows(uid):
    try:
        return db_query(
            "SELECT id, bonus_type, min_uc, max_uc, min_amount FROM user_bonuses WHERE user_id=? AND used=0",
            (uid,),
        ) or []
    except Exception:
        return [
            (bid, bt, min_uc, max_uc, 0)
            for bid, bt, min_uc, max_uc in db_query(
                "SELECT id, bonus_type, min_uc, max_uc FROM user_bonuses WHERE user_id=? AND used=0",
                (uid,),
            ) or []
        ]


def _pack_uc_amount(pack_name):
    match = re.search(r"^(\d+)\s*UC", str(pack_name or ""))
    return int(match.group(1)) if match else 0


def bonus_discount_pct_for_pack(bonus_type, min_uc, max_uc, min_amount, pack_name):
    """Return the percent a personal bonus grants for this pack, or 0 if ineligible."""
    if shop_plus.is_vip_pack(pack_name):
        return 0
    bt = str(bonus_type or "")
    pack_price_for_min = get_effective_price(pack_name)
    if not _bonus_row_min_amount_ok(min_amount, pack_price_for_min):
        return 0
    if pack_name in SMALL_UC and bt.startswith("discount_small_"):
        try:
            pct = int(bt.split("_")[-1])
        except Exception:
            pct = 0
        return pct if pct in (1, 2, 3, 4, 5) else 0
    if pack_name in MEDIUM_UC and bt.startswith("discount_medium_"):
        try:
            pct = int(bt.split("_")[-1])
        except Exception:
            pct = 0
        return pct if pct in (1, 2) else 0
    if bt.startswith("discount_custom_"):
        min_uc_n = int(min_uc or 0)
        max_uc_n = int(max_uc or 0)
        pack_uc = _pack_uc_amount(pack_name)
        if min_uc_n or max_uc_n:
            uc_ok = pack_uc > 0 and (min_uc_n <= pack_uc <= (max_uc_n or 999999))
        else:
            uc_ok = True
        if not uc_ok:
            return 0
        try:
            pct = int(bt.split("_")[2])
        except Exception:
            pct = 0
        return pct if pct > 0 else 0
    return 0


def _bonus_discount_label(bonus_type, min_uc=0, max_uc=0):
    bt = str(bonus_type or "")
    if bt.startswith("discount_custom_"):
        try:
            pct = int(bt.split("_")[2])
        except Exception:
            pct = 0
        return _custom_discount_bonus_name(pct, min_uc, max_uc)
    return BONUS_TYPES.get(bt, bt)



REVIEW_DISCOUNT_PCT = 1


def review_discount_available(user_id):
    """True when the user holds an unused 1% review discount."""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return False
    if uid <= 0:
        return False
    try:
        row = db_query_one("SELECT available FROM review_discounts WHERE user_id=?", (uid,))
    except Exception:
        return False
    return bool(row and int(row[0] or 0) == 1)


def _review_discount_candidate_orders(uid, order_id=None):
    """Completed orders of this user that have not yet backed a review reward."""
    if order_id:
        rows = db_query(
            "SELECT id FROM orders WHERE id=? AND chat_id=? AND status='done'",
            (str(order_id), uid),
        ) or []
    else:
        rows = db_query(
            "SELECT id FROM orders WHERE chat_id=? AND status='done' ORDER BY created_at DESC, id DESC LIMIT 200",
            (uid,),
        ) or []
    used = {
        str(r[0])
        for r in (db_query("SELECT grant_key FROM review_discount_grants WHERE user_id=?", (uid,)) or [])
    }
    return [str(r[0]) for r in rows if r and r[0] is not None and str(r[0]) not in used]


def grant_review_discount_for_review(user_id, order_id=None):
    """Grant the 1% next-order review discount after a genuine review.

    Anti-abuse:
    - Only a completed (status='done') order of this user can back a reward.
    - Each completed order can back at most one reward, ever (review_discount_grants).
    - Never stacks: if an unused review discount is already held, nothing new is granted
      and no completed order is spent.
    - Order-linked bot reviews only count for that specific order.
    """
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return False
    if uid <= 0:
        return False
    try:
        if review_discount_available(uid):
            return False
        candidates = _review_discount_candidate_orders(uid, order_id)
        for candidate in candidates:
            cur = db_exec(
                "INSERT OR IGNORE INTO review_discount_grants (user_id, grant_key, created_at) VALUES (?,?,?)",
                (uid, candidate, created_at_now()),
            )
            if _exec_rowcount(cur) != 1:
                continue
            db_exec(
                "INSERT OR IGNORE INTO review_discounts (user_id, available, pct, updated_at) VALUES (?,0,?,?)",
                (uid, REVIEW_DISCOUNT_PCT, created_at_now()),
            )
            upd = db_exec(
                "UPDATE review_discounts SET available=1, pct=?, updated_at=? WHERE user_id=? AND available=0",
                (REVIEW_DISCOUNT_PCT, created_at_now(), uid),
            )
            if _exec_rowcount(upd) == 1:
                invalidate_user_read_cache(uid)
                return True
            # Lost a race with a concurrent review: give the order's eligibility back.
            db_exec("DELETE FROM review_discount_grants WHERE user_id=? AND grant_key=?", (uid, candidate))
            return False
        return False
    except Exception as exc:
        logging.warning("review discount grant failed for %s: %s", uid, exc)
        return False


def consume_review_discount(user_id):
    """Atomically spend the unused review discount. Returns True if it was spent now."""
    try:
        cur = db_exec(
            "UPDATE review_discounts SET available=0, updated_at=? WHERE user_id=? AND available=1",
            (created_at_now(), int(user_id)),
        )
    except Exception:
        return False
    ok = _exec_rowcount(cur) == 1
    if ok:
        invalidate_user_read_cache(user_id)
    return ok


def restore_review_discount(user_id):
    """Give back a spent review discount (order failed or was canceled). Still capped at one."""
    try:
        uid = int(user_id or 0)
        if uid <= 0:
            return
        db_exec(
            "INSERT OR IGNORE INTO review_discounts (user_id, available, pct, updated_at) VALUES (?,0,?,?)",
            (uid, REVIEW_DISCOUNT_PCT, created_at_now()),
        )
        db_exec(
            "UPDATE review_discounts SET available=1, updated_at=? WHERE user_id=?",
            (created_at_now(), uid),
        )
        invalidate_user_read_cache(uid)
    except Exception as exc:
        logging.warning("review discount restore failed for %s: %s", user_id, exc)


def review_discount_tg_price(user_id, amount):
    """Apply the 1% review discount to a Stars/Premium price when the user holds one."""
    base = int(amount or 0)
    if base > 0 and review_discount_available(user_id):
        return shop_plus.apply_percent_discount(base, REVIEW_DISCOUNT_PCT), True
    return base, False


def get_user_discount(uid, pack_name):
    if shop_plus.is_vip_pack(pack_name):
        return 0, None, None
    small_best = None
    medium_best = None
    custom_best_pct, custom_best_id = 0, None
    for row in _unused_user_bonus_rows(uid):
        bid, bt, min_uc, max_uc, min_amount = row
        bt = str(bt or "")
        pct = bonus_discount_pct_for_pack(bt, min_uc, max_uc, min_amount, pack_name)
        if pct <= 0:
            continue
        if pack_name in SMALL_UC and bt.startswith("discount_small_"):
            if small_best is None or pct > small_best[0]:
                small_best = (pct, bid)
        elif pack_name in MEDIUM_UC and bt.startswith("discount_medium_"):
            if medium_best is None or pct > medium_best[0]:
                medium_best = (pct, bid)
        elif bt.startswith("discount_custom_"):
            if pct > custom_best_pct:
                custom_best_pct, custom_best_id = pct, bid
    candidates = []
    if small_best:
        candidates.append((small_best[0], "promo", small_best[1]))
    if medium_best:
        candidates.append((medium_best[0], "promo", medium_best[1]))
    if custom_best_pct > 0:
        candidates.append((custom_best_pct, "promo", custom_best_id))
    if candidates:
        best_pct, best_src, best_id = max(candidates, key=lambda item: item[0])
        if best_pct > REVIEW_DISCOUNT_PCT or not review_discount_available(uid):
            return best_pct, best_src, best_id
    r = db_query_one("SELECT id FROM ref_discounts WHERE user_id=? LIMIT 1", (uid,))
    if r: return 1, "ref", r[0]
    if review_discount_available(uid):
        return REVIEW_DISCOUNT_PCT, "review", uid
    if candidates:
        best_pct, best_src, best_id = max(candidates, key=lambda item: item[0])
        return best_pct, best_src, best_id
    return 0, None, None


def _canonical_mix_pack_name(packs) -> str:
    """Server-built mix name in the same format the Mini App shows.

    Example: '🎮 Мікс UC: 60 UC + 325 UC (385 UC)'. Never trusts the client string.
    """
    labels, total_uc = [], 0
    for item in packs or []:
        name = str(item or "")
        m = re.search(r"(\d+)\s*UC", name)
        if m:
            labels.append(f"{m.group(1)} UC")
            total_uc += int(m.group(1))
        else:
            labels.append(name.split(" - ")[0])
    return f"🎮 Мікс UC: {' + '.join(labels)} ({total_uc} UC)"


def _checkout_packs_from_request(pack, mix_packs):
    if mix_packs is not None:
        if not isinstance(mix_packs, list) or len(mix_packs) < 2:
            return None, "Невірний мікс"
        packs = [str(item) for item in mix_packs]
        for mp in packs:
            if mp not in ALL_PACKS:
                return None, f"Пак не знайдено: {mp}"
            if shop_plus.is_vip_pack(mp) or not _is_valid_mix_uc_pack(mp):
                return None, "У мікс можна додавати лише UC-паки. VIP та інші товари недоступні в міксі."
        return packs, None
    pack_name = str(pack or "")
    if pack_name not in ALL_PACKS:
        return None, "Пак не знайдено"
    return [pack_name], None


def _quote_checkout_selection(user_id, packs, disc_pct, apply_vip):
    if not packs:
        return {"ok": False, "error": "Пак не знайдено"}
    if shop_plus.is_vip_pack(packs[0]) and len(packs) == 1:
        price = get_effective_price(packs[0])
        return {
            "ok": True,
            "final_price": price,
            "vip_pct": 0,
            "discount_pct": 0,
            "subtotal": price,
        }
    return shop_plus.quote_pubg_order(user_id, packs, disc_pct, apply_vip=apply_vip)


def _auto_checkout_discount(user_id, pack_name):
    disc_pct, disc_src, disc_id = get_user_discount(user_id, pack_name)
    return {
        "ok": True,
        "choice": "auto",
        "disc_pct": int(disc_pct or 0),
        "disc_src": disc_src,
        "disc_id": disc_id,
        "apply_vip": True,
        "consume": bool(disc_pct),
    }


def resolve_checkout_discount_choice(user_id, pack_name, data):
    """Honor an explicit buyer discount choice, or keep legacy auto-apply."""
    data = data or {}
    raw = data.get("discount_choice", None)
    bonus_id = _parse_int(data.get("discount_bonus_id"), 0) or 0
    ref_id = _parse_int(data.get("discount_ref_id"), 0) or 0
    if raw is None or str(raw).strip() == "":
        if bonus_id or ref_id:
            raw = f"bonus:{bonus_id}" if bonus_id else f"ref:{ref_id}"
        else:
            return _auto_checkout_discount(user_id, pack_name)
    choice = str(raw).strip().lower()
    if choice in ("auto", "default"):
        return _auto_checkout_discount(user_id, pack_name)
    if choice in ("none", "no", "0", "off"):
        return {
            "ok": True,
            "choice": "none",
            "disc_pct": 0,
            "disc_src": None,
            "disc_id": None,
            "apply_vip": False,
            "consume": False,
        }
    if choice == "vip":
        vip_pct = shop_plus.vip_discount_pct_for_pack(user_id, pack_name)
        if vip_pct <= 0:
            return {"ok": False, "error": "VIP-знижка зараз недоступна"}
        return {
            "ok": True,
            "choice": "vip",
            "disc_pct": 0,
            "disc_src": None,
            "disc_id": None,
            "apply_vip": True,
            "consume": False,
        }
    if choice.startswith("bonus:"):
        bonus_id = _parse_int(choice.split(":", 1)[1], 0) or 0
        choice = "bonus"
    if choice.startswith("ref:"):
        ref_id = _parse_int(choice.split(":", 1)[1], 0) or 0
        choice = "ref"
    if choice in ("bonus", "promo", "personal"):
        if bonus_id <= 0:
            return {"ok": False, "error": "Невірний вибір знижки"}
        try:
            row = db_query_one(
                "SELECT id, user_id, bonus_type, min_uc, max_uc, min_amount, used FROM user_bonuses WHERE id=?",
                (bonus_id,),
            )
        except Exception:
            legacy = db_query_one(
                "SELECT id, user_id, bonus_type, min_uc, max_uc, used FROM user_bonuses WHERE id=?",
                (bonus_id,),
            )
            row = (legacy[0], legacy[1], legacy[2], legacy[3], legacy[4], 0, legacy[5]) if legacy else None
        if not row:
            return {"ok": False, "error": "Знижку не знайдено або вже використано"}
        _bid, owner_id, bonus_type, min_uc, max_uc, min_amount, used = row
        if int(owner_id or 0) != int(user_id or 0):
            return {"ok": False, "error": "Знижку не знайдено або вже використано"}
        if int(used or 0) != 0:
            return {"ok": False, "error": "Знижку вже використано. Оновіть сторінку і спробуйте ще раз."}
        pct = bonus_discount_pct_for_pack(bonus_type, min_uc, max_uc, min_amount, pack_name)
        if pct <= 0:
            return {"ok": False, "error": "Ця знижка недоступна для цього замовлення"}
        return {
            "ok": True,
            "choice": f"bonus:{bonus_id}",
            "disc_pct": pct,
            "disc_src": "promo",
            "disc_id": bonus_id,
            "apply_vip": True,
            "consume": True,
        }
    if choice in ("review", "review_discount"):
        if shop_plus.is_vip_pack(pack_name):
            return {"ok": False, "error": "Ця знижка недоступна для цього замовлення"}
        if not review_discount_available(user_id):
            return {"ok": False, "error": "Знижку не знайдено або вже використано"}
        return {
            "ok": True,
            "choice": "review",
            "disc_pct": REVIEW_DISCOUNT_PCT,
            "disc_src": "review",
            "disc_id": user_id,
            "apply_vip": True,
            "consume": True,
        }
    if choice in ("ref", "referral"):
        if ref_id > 0:
            row = db_query_one("SELECT id, user_id FROM ref_discounts WHERE id=?", (ref_id,))
        else:
            row = db_query_one("SELECT id, user_id FROM ref_discounts WHERE user_id=? LIMIT 1", (user_id,))
            if row:
                row = (row[0], row[1])
        if not row or int(row[1] or 0) != int(user_id or 0):
            return {"ok": False, "error": "Знижку не знайдено або вже використано"}
        if shop_plus.is_vip_pack(pack_name):
            return {"ok": False, "error": "Ця знижка недоступна для цього замовлення"}
        return {
            "ok": True,
            "choice": f"ref:{int(row[0])}",
            "disc_pct": 1,
            "disc_src": "ref",
            "disc_id": int(row[0]),
            "apply_vip": True,
            "consume": True,
        }
    return {"ok": False, "error": "Невірний вибір знижки"}


def list_checkout_discount_options(user_id, packs):
    packs = [str(p) for p in (packs or []) if p]
    if not packs:
        return {"ok": False, "error": "Пак не знайдено"}
    first = packs[0]
    auto = _auto_checkout_discount(user_id, first)
    auto_quote = _quote_checkout_selection(user_id, packs, auto["disc_pct"], True)
    if not auto_quote.get("ok", True):
        return {"ok": False, "error": auto_quote.get("error") or "Невірний мікс"}

    def _option(choice_id, kind, name, pct, disc_pct, apply_vip, bonus_id=None, ref_id=None):
        quote = _quote_checkout_selection(user_id, packs, disc_pct, apply_vip)
        if not quote.get("ok", True):
            return None
        return {
            "id": choice_id,
            "kind": kind,
            "name": name,
            "pct": int(pct or 0),
            "vip_pct": int(quote.get("vip_pct") or 0),
            "discount_pct": int(quote.get("discount_pct") or 0),
            "price": int(quote.get("final_price") or 0),
            "bonus_id": bonus_id,
            "ref_id": ref_id,
            "one_time": kind in ("bonus", "ref", "review"),
        }

    options = []
    none_opt = _option("none", "none", "Без знижки", 0, 0, False)
    if none_opt:
        options.append(none_opt)
    vip_pct = 0
    if not shop_plus.is_vip_pack(first):
        for pack in packs:
            pack_vip = shop_plus.vip_discount_pct_for_pack(user_id, pack)
            if pack_vip:
                vip_pct = pack_vip
                break
        if vip_pct > 0:
            vip_opt = _option("vip", "vip", f"VIP −{vip_pct}%", vip_pct, 0, True)
            if vip_opt:
                options.append(vip_opt)
        for bid, bt, min_uc, max_uc, min_amount in _unused_user_bonus_rows(user_id):
            pct = bonus_discount_pct_for_pack(bt, min_uc, max_uc, min_amount, first)
            if pct <= 0:
                continue
            label = _bonus_discount_label(bt, min_uc, max_uc)
            bonus_opt = _option(f"bonus:{int(bid)}", "bonus", label, pct, pct, True, bonus_id=int(bid))
            if bonus_opt:
                options.append(bonus_opt)
        for ref_row in db_query("SELECT id FROM ref_discounts WHERE user_id=?", (user_id,)) or []:
            ref_opt = _option(
                f"ref:{int(ref_row[0])}",
                "ref",
                "Реферальна знижка 1%",
                1,
                1,
                True,
                ref_id=int(ref_row[0]),
            )
            if ref_opt:
                options.append(ref_opt)
        if review_discount_available(user_id):
            review_opt = _option("review", "review", "🎁 Знижка за відгук -1%", REVIEW_DISCOUNT_PCT, REVIEW_DISCOUNT_PCT, True)
            if review_opt:
                options.append(review_opt)

    default_id = "none"
    if auto.get("disc_src") == "review":
        default_id = "review"
    elif auto.get("disc_src") == "promo" and auto.get("disc_id"):
        default_id = f"bonus:{int(auto['disc_id'])}"
    elif auto.get("disc_src") == "ref" and auto.get("disc_id"):
        default_id = f"ref:{int(auto['disc_id'])}"
    elif int(auto_quote.get("vip_pct") or 0) > 0:
        default_id = "vip"
    if default_id not in {item["id"] for item in options}:
        default_id = "none"
    default_opt = next((item for item in options if item["id"] == default_id), options[0] if options else None)
    return {
        "ok": True,
        "pack": first,
        "packs": packs,
        "options": options,
        "default_id": default_id,
        "base_price": int((none_opt or {}).get("price") or 0),
        "default_price": int((default_opt or {}).get("price") or 0),
        "selector": bool(options) and not shop_plus.is_vip_pack(first),
    }


def apply_discount(price, pct):
    return shop_plus.apply_percent_discount(price, pct)


def _is_valid_mix_uc_pack(pack):
    """Mix orders may contain only catalog UC packs, never VIP or other products."""
    name = str(pack or "")
    if not name or name not in PACKS:
        return False
    if shop_plus.is_vip_pack(name):
        return False
    return True


def _consume_checkout_discount(disc_pct, disc_src, disc_id):
    """Atomically consume a single-use bonus or referral discount. Returns (ok, bonus_id, ref_used)."""
    if not disc_pct:
        return True, None, 0
    if disc_src == "promo":
        cur = db_exec("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0", (disc_id,))
        if _exec_rowcount(cur) != 1:
            return False, None, 0
        return True, disc_id, 0
    if disc_src == "ref":
        cur = db_exec("DELETE FROM ref_discounts WHERE id=?", (disc_id,))
        if _exec_rowcount(cur) != 1:
            return False, None, 0
        return True, None, 1
    if disc_src == "review":
        if not consume_review_discount(disc_id):
            return False, None, 0
        return True, None, 2
    return True, None, 0


def _restore_checkout_discount(user_id, bonus_id, ref_used, review_used=0):
    try:
        bid = int(bonus_id or 0)
    except (TypeError, ValueError):
        bid = 0
    if bid > 0:
        db_exec("UPDATE user_bonuses SET used=0 WHERE id=?", (bid,))
    if int(ref_used or 0) == 1:
        db_exec(
            "INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)",
            (user_id, created_at_now()),
        )
    if int(ref_used or 0) == 2 or int(review_used or 0):
        restore_review_discount(user_id)


def cancel_order_and_refund(order_id):
    """Cancel a pending order and restore consumed bonus, referral discount, and points once."""
    order_id = str(order_id or "").strip()
    if not order_id:
        return False
    try:
        row = db_query_one(
            "SELECT chat_id, status, bonus_id, ref_discount_used, points_used, refunded, referral_paid_uah FROM orders WHERE id=?",
            (order_id,),
        )
    except Exception:
        try:
            row = db_query_one(
                "SELECT chat_id, status, bonus_id, ref_discount_used, points_used, refunded FROM orders WHERE id=?",
                (order_id,),
            )
            if row:
                row = (row[0], row[1], row[2], row[3], row[4], row[5], 0)
        except Exception:
            row = db_query_one("SELECT chat_id, status FROM orders WHERE id=?", (order_id,))
            if not row:
                return False
            row = (row[0], row[1], None, 0, 0, 0, 0)
    if not row:
        return False
    chat_id, status, bonus_id, ref_used, points_used, refunded, referral_paid = row
    if str(status or "") != "pending":
        return False
    cur = db_exec(
        "UPDATE orders SET status='canceled' WHERE id=? AND status=?",
        (order_id, "pending"),
    )
    if _exec_rowcount(cur) != 1:
        return False
    already_refunded = int(refunded or 0) == 1
    if already_refunded:
        return True
    try:
        bid = int(bonus_id or 0)
    except (TypeError, ValueError):
        bid = 0
    if bid > 0:
        db_exec("UPDATE user_bonuses SET used=0 WHERE id=?", (bid,))
    if int(ref_used or 0):
        db_exec(
            "INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)",
            (chat_id, created_at_now()),
        )
    try:
        review_used_row = db_query_one("SELECT review_discount_used FROM orders WHERE id=?", (order_id,))
        if review_used_row and int(review_used_row[0] or 0) == 1:
            restore_review_discount(chat_id)
            db_exec("UPDATE orders SET review_discount_used=0 WHERE id=?", (order_id,))
    except Exception as review_restore_exc:
        logging.warning(f"review discount restore failed for {order_id}: {review_restore_exc}")
    try:
        pts = int(points_used or 0)
    except (TypeError, ValueError):
        pts = 0
    if pts > 0:
        add_points(chat_id, pts, f"Повернення балів за скасоване замовлення {order_id}", notify=False)
    try:
        growth_features.refund_referral_for_order(order_id)
    except Exception as referral_refund_exc:
        logging.warning(f"referral refund failed for {order_id}: {referral_refund_exc}")
    _refund_gift_hold(order_id)
    try:
        db_exec("UPDATE orders SET refunded=1 WHERE id=?", (order_id,))
    except Exception:
        pass
    if chat_id:
        invalidate_user_read_cache(chat_id)
    return True

def uses_left_label(uses_left, total_uses=None):
    if uses_left is None or uses_left == -1: return "∞ безліміт"
    if total_uses is not None and total_uses != -1:
        return f"{uses_left}/{total_uses} активацій"
    return f"{uses_left} активацій залишилось"


_MINIAPP_VERSION_CACHE = {"mtime": None, "ver": ""}


def _get_miniapp_version():
    try:
        st = os.stat(MINIAPP_HTML_PATH)
        if _MINIAPP_VERSION_CACHE["mtime"] == st.st_mtime_ns and _MINIAPP_VERSION_CACHE["ver"]:
            return _MINIAPP_VERSION_CACHE["ver"]
        import hashlib
        with open(MINIAPP_HTML_PATH, "rb") as f:
            ver = hashlib.sha256(f.read()).hexdigest()[:8]
        _MINIAPP_VERSION_CACHE["mtime"] = st.st_mtime_ns
        _MINIAPP_VERSION_CACHE["ver"] = ver
        return ver
    except Exception:
        return ""


def _append_miniapp_version(url):
    url = (url or "").strip()
    if not url:
        return ""
    ver = _get_miniapp_version()
    if not ver:
        return url
    parsed = urllib.parse.urlsplit(url)
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True) if k != "v"]
    pairs.append(("v", ver))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(pairs), parsed.fragment))


def get_miniapp_url():
    webapp_url = os.environ.get("WEBAPP_URL", "").strip()
    if webapp_url:
        return _append_miniapp_version(webapp_url)
    domain = _get_domain()
    if domain:
        clean_domain = domain.replace("https://", "").replace("http://", "").strip("/")
        if clean_domain:
            return _append_miniapp_version(f"https://{clean_domain}/app")
    logging.warning("BOT_DOMAIN/WEBAPP_URL не задані — кнопка Mini App не буде працювати! Встанови змінну BOT_DOMAIN або WEBAPP_URL.")
    return ""


def _kyiv_now(now=None):
    """Current time in Kyiv, independent of the server clock zone."""
    from datetime import timezone
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        for zone_name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return now.astimezone(ZoneInfo(zone_name))
            except Exception:
                continue
    except Exception:
        pass
    try:
        import pytz
        for zone_name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return now.astimezone(pytz.timezone(zone_name))
            except Exception:
                continue
    except Exception:
        pass
    # Last resort: EU daylight-saving rule used by Kyiv (UTC+3 in summer, UTC+2 otherwise).
    utc = now.astimezone(timezone.utc)
    year = utc.year
    def _last_sunday(month):
        day = datetime(year, month, 31, tzinfo=timezone.utc)
        return day - timedelta(days=(day.weekday() + 1) % 7)
    start = _last_sunday(3).replace(hour=1)
    end = _last_sunday(10).replace(hour=1)
    offset = 3 if start <= utc < end else 2
    return utc + timedelta(hours=offset)


def nezuko_time_scene(hour=None):
    """Time-of-day Nezuko scene for Kyiv time: morning, day, evening, night."""
    if hour is None:
        hour = _kyiv_now().hour
    hour = int(hour)
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "day"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def nezuko_time_scene_path(hour=None):
    """Path to the Kyiv time-of-day Nezuko image, falling back to the classic background."""
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "attached_assets")
    scene_path = os.path.join(base, f"nezuko_bg_{nezuko_time_scene(hour)}.jpg")
    if os.path.exists(scene_path):
        return scene_path
    return os.path.join(base, "nezuko_bg.png")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    user_states[uid] = None
    existed = db_query_one("SELECT user_id FROM user_profile WHERE user_id=?", (uid,))
    update_user_profile(uid, username=(update.effective_user.username or None))
    if context.args:
        arg = context.args[0]
        if arg.startswith("ref_"):
            try:
                referrer_id = int(arg[4:])
                if (not existed) and referrer_id > 0 and referrer_id != uid and not db_query_one("SELECT referred_id FROM referrals WHERE referred_id=?", (uid,)):
                    db_exec("INSERT OR IGNORE INTO referrals (referrer_id, referred_id, created_at) VALUES (?,?,?)", (referrer_id, uid, created_at_now()))
            except: pass
        elif arg.startswith("src_"):
            shop_plus.record_acquisition_source(uid, arg, is_new_user=not bool(existed))
    webapp_url = get_miniapp_url()
    lang = i18n.get_user_lang(uid)
    if webapp_url:
        mini_app_btn = InlineKeyboardMarkup([[
            InlineKeyboardButton(i18n.t(lang, "btn_miniapp"), web_app=WebAppInfo(url=webapp_url))
        ]])
    else:
        mini_app_btn = None
    hello = i18n.t(lang, "start_hello")
    if lang == "uk":
        hello = (
            "🌸 Nezuko UC Shop\n\n"
            "Вітаю!\n"
            "Тут можна швидко та зручно придбати:\n"
            "• UC та Prime для PUBG Mobile\n"
            "• Telegram Premium\n"
            "• Зірки (Stars)\n\n"
            "Telegram-послуги (Premium і зірки) доступні тільки в Mini App.\n\n"
            "Обери зручний спосіб:\n"
            "• Відкрити Mini App\n"
            "• Або скористатися кнопками нижче"
        )
    await update.message.reply_text(hello, reply_markup=mini_app_btn)
    await update.message.reply_text(i18n.t(lang, "start_choose"), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))

async def achievements_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    earned = db_query("SELECT achievement_id FROM user_achievements WHERE user_id=?", (uid,))
    earned_set = {r[0] for r in earned}
    total_all = len(ACHIEVEMENTS)
    msg = i18n.tu(uid, "achs_title", earned=len(earned_set), total=total_all)
    for aid, ach in ACHIEVEMENTS.items():
        if aid in earned_set:
            msg += f"✅ {ach['emoji']} {ach['name']}\n"
        else:
            msg += f"🔒 ??? ({ach['hint']})\n"
    await update.message.reply_text(msg[:4096])

async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    update_user_profile(uid, username=(update.effective_user.username or None))
    done_orders = db_query("SELECT pack, amount FROM orders WHERE chat_id=? AND status='done'", (uid,))
    total_spent = sum(order_amount_or_current_price(r[1], r[0]) for r in done_orders)
    total_uc = 0
    for pack, _amount in done_orders:
        total_uc += growth_features.uc_amount_from_pack(pack)
    pts = get_points(uid)
    ach_count = db_query_one("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (uid,))[0]
    profile = db_query_one("SELECT first_seen FROM user_profile WHERE user_id=?", (uid,))
    first_seen = (profile[0] or "")[:10] if profile else "—"
    vip = shop_plus.get_user_vip(uid)
    vip_line = ""
    lang = i18n.get_user_lang(uid)
    if vip.get("active"):
        vip_line = i18n.t(
            lang, "vip_line",
            name=vip.get("name"), until=vip.get("expires_at"),
            disc=vip.get("discount_pct"), pts=vip.get("points_pct"),
        )
    await update.message.reply_text(
        i18n.t(lang, "profile_title") + i18n.t(
            lang, "profile_body",
            uid=uid, since=first_seen, vip=vip_line, spent=total_spent,
            uc=total_uc, orders=len(done_orders), pts=pts,
            achs=ach_count, total=len(ACHIEVEMENTS),
            lang_name=i18n.lang_name(lang),
        ),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(i18n.LANG_NATIVE["uk"], callback_data="setlang:uk"),
            InlineKeyboardButton(i18n.LANG_NATIVE["ru"], callback_data="setlang:ru"),
            InlineKeyboardButton(i18n.LANG_NATIVE["en"], callback_data="setlang:en"),
        ]]),
    )


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    lang = i18n.get_user_lang(uid)
    await update.message.reply_text(
        i18n.t(lang, "lang_prompt"),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(i18n.LANG_NATIVE["uk"], callback_data="setlang:uk"),
            InlineKeyboardButton(i18n.LANG_NATIVE["ru"], callback_data="setlang:ru"),
            InlineKeyboardButton(i18n.LANG_NATIVE["en"], callback_data="setlang:en"),
        ]]),
    )

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_admin(uid):
        if not _admin_session_valid(uid):
            _admin_logout(uid)
            user_states[uid] = "WAIT_PASS"
            await update.message.reply_text("⏰ Сесія закінчилась. Введіть пароль:", reply_markup=ReplyKeyboardRemove())
            return
        _admin_touch(uid)
        user_states[uid] = "ADMIN_MODE"
        await update.message.reply_text("🔘 Адмін-панель:", reply_markup=ReplyKeyboardMarkup(ADMIN_KB, resize_keyboard=True))
    else:
        user_states[uid] = "WAIT_PASS"
        await update.message.reply_text("🔑 Пароль:", reply_markup=ReplyKeyboardRemove())

async def shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(i18n.tu(uid, "shop_choose_cat_mark"), reply_markup=get_shop_kb(uid))

async def buy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(i18n.tu(uid, "choose_pack"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in PACKS.keys()], resize_keyboard=True))

async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    lang = i18n.get_user_lang(uid)
    btns = InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t(lang, "support_q"), callback_data="tkt_cat_💬 Питання/Спілкування")],
        [InlineKeyboardButton(i18n.t(lang, "support_bug"), callback_data="tkt_cat_🐛 Баг")],
        [InlineKeyboardButton(i18n.t(lang, "support_order"), callback_data="tkt_cat_📦 Проблема з замовленням")],
        [InlineKeyboardButton(i18n.t(lang, "support_pay"), callback_data="tkt_cat_💳 Питання по оплаті")],
        [InlineKeyboardButton(i18n.t(lang, "support_manager"), url="https://t.me/Manager_Nezuko")],
    ])
    await update.message.reply_text(
        i18n.t(lang, "support_title"),
        reply_markup=btns, parse_mode="Markdown"
    )

DEFAULT_POLICY_TEXT = i18n.POLICY_TEXTS["uk"]

def get_policy_text(lang=None, user_id=None) -> str:
    saved = get_setting("policy_text")
    code = lang or (i18n.get_user_lang(user_id) if user_id else "uk")
    return i18n.policy_for_lang(code, saved)

def policy_text_for_display(text: str) -> str:
    """Mini App shows policy as plain/HTML text, so drop Markdown escapes."""
    return (text or "").replace("\\_", "_")

def policy_text_for_telegram(text: str) -> str:
    """Keep Telegram Markdown from treating underscores in @handles as italics."""
    clean = policy_text_for_display(text)
    return re.sub(r'(@[A-Za-z0-9]+)_([A-Za-z0-9_]+)', r'\1\\_\2', clean)

async def policy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    txt = policy_text_for_telegram(get_policy_text(user_id=uid))
    try:
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception:
        try:
            await update.message.reply_text(txt)
        except Exception:
            pass

async def reviews_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    review_id_col = _reviews_id_column()
    revs = db_query(f"SELECT user, text FROM reviews ORDER BY {review_id_col} DESC LIMIT 15")
    uid = update.effective_user.id
    if not revs:
        await update.message.reply_text(i18n.tu(uid, "no_reviews")); return
    msg = i18n.tu(uid, "reviews_title")
    for r in revs: msg += f"👤 {r[0]}: {r[1]}\n\n"
    await update.message.reply_text(msg[:4096])

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    order = db_query_one("SELECT id, pack, status FROM orders WHERE chat_id=? ORDER BY created_at DESC, id DESC LIMIT 1", (uid,))
    if not order:
        await update.message.reply_text(i18n.tu(uid, "no_orders")); return
    await update.message.reply_text(i18n.tu(uid, "last_order", id=order[0], pack=order[1], status=status_text(order[2], user_id=uid)))

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    orders = db_query("SELECT id, pack, status FROM orders WHERE chat_id=? ORDER BY created_at DESC, id DESC LIMIT 5", (uid,))
    if not orders:
        await update.message.reply_text(i18n.tu(uid, "no_orders_mark")); return
    msg = i18n.tu(uid, "recent_orders")
    for o in orders: msg += f"🆔 {o[0]}\n🎁 {o[1]}\n📌 {status_text(o[2], user_id=uid)}\n\n"
    await update.message.reply_text(msg)

async def faq_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    lang = i18n.get_user_lang(uid)
    labels = {"uk": "💬 Написати менеджеру", "ru": "💬 Написать менеджеру", "en": "💬 Message the manager"}
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(labels.get(lang, labels["uk"]), url=customer_features.manager_url())]])
    await update.message.reply_text(customer_features.faq_text(lang), reply_markup=markup, parse_mode="HTML")


async def gift_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    lang = i18n.get_user_lang(uid)
    stars_rate = get_effective_stars_rate()
    rows = []
    for item in gift_certificates.public_catalog(stars_rate):
        rows.append([InlineKeyboardButton(
            i18n.t(lang, "gift_buy_amount", amount=item["amount_uah"], stars=item["stars"]),
            callback_data=f"giftbuy_{item['amount_uah']}",
        )])
    await update.message.reply_text(i18n.t(lang, "gift_menu"), reply_markup=InlineKeyboardMarkup(rows))


async def redeem_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    args = context.args or []
    if not args:
        await update.message.reply_text(i18n.tu(uid, "gift_redeem_usage"))
        return
    result = gift_certificates.redeem(uid, args[0])
    if result.get("ok"):
        await update.message.reply_text(i18n.tu(uid, "gift_redeem_ok", amount=result.get("amount_uah"), balance=result.get("balance_uah")))
    else:
        await update.message.reply_text(result.get("error") or i18n.tu(uid, "gift_redeem_fail"))


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(i18n.tu(uid, "help_text"))

async def mypromos_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    bonuses = db_query("SELECT bonus_type, bonus_value FROM user_bonuses WHERE user_id=? AND used=0", (uid,))
    ref_discounts = db_query("SELECT id FROM ref_discounts WHERE user_id=?", (uid,))
    pts = get_points(uid)
    if not bonuses and not ref_discounts:
        await update.message.reply_text(i18n.tu(uid, "no_bonuses", pts=pts)); return
    msg = i18n.tu(uid, "active_bonuses")
    counts = {}
    for bt, _ in bonuses:
        counts[bt] = counts.get(bt, 0) + 1
    for bt, cnt in counts.items():
        msg += f"✅ {BONUS_TYPES.get(bt, bt)} × {cnt}\n"
    if ref_discounts:
        msg += i18n.tu(uid, "ref_discount", n=len(ref_discounts))
    msg += i18n.tu(uid, "points_line", pts=pts)
    await update.message.reply_text(msg)

async def calc_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    args = context.args
    if args:
        raw = args[0].replace(" ", "").replace(",", "").replace("грн", "")
        if raw.isdigit():
            budget = int(raw)
            if budget < 1 or budget > 500000:
                await update.message.reply_text(i18n.tu(uid, "calc_range")); return
            await update.message.reply_text(format_calc_result(budget, i18n.get_user_lang(uid)), parse_mode="Markdown"); return
    user_states[uid] = "WAIT_CALC_BUDGET"
    await update.message.reply_text(
        i18n.tu(uid, "calc_intro"),
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove()
    )

async def orders_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    orders = db_query("SELECT id, user, pack, player_id, chat_id FROM orders WHERE status='pending'")
    if not orders:
        await update.message.reply_text("📭 Немає замовлень."); return
    for o in orders:
        btns = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data=f"ok_{o[0]}"), InlineKeyboardButton("❌ Відхилити", callback_data=f"no_{o[0]}")]])
        await update.message.reply_text(f"📦 {dynamic_label(o[2])}\n👤 {user_label(o[1], o[4])}\n🎮 ID: `{o[3]}`\n🆔 `{o[0]}`", reply_markup=btns)

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    done_count     = db_query_one("SELECT COUNT(*) FROM orders WHERE status='done'")[0]
    canceled_count = db_query_one("SELECT COUNT(*) FROM orders WHERE status='canceled'")[0]
    pending_count  = db_query_one("SELECT COUNT(*) FROM orders WHERE status='pending'")[0]
    total_sum      = get_done_sum()
    today_sum      = get_done_sum(today_only=True)
    total_users    = db_query_one("SELECT COUNT(*) FROM user_profile")[0]
    today          = datetime.now().strftime("%Y-%m-%d")
    new_today      = db_query_one("SELECT COUNT(*) FROM user_profile WHERE first_seen LIKE ?", (f"{today}%",))[0]
    banned_count   = db_query_one("SELECT COUNT(*) FROM banned_users")[0]
    banned_rows    = db_query("SELECT user_id, reason, banned_at FROM banned_users ORDER BY banned_at DESC LIMIT 5")

    text = (
        f"📊 Статистика магазину\n"
        f"{'─'*28}\n"
        f"✅ Виконано замовлень: {done_count}\n"
        f"⏳ Очікують: {pending_count}\n"
        f"❌ Відхилено: {canceled_count}\n"
        f"{'─'*28}\n"
        f"💰 Загальна сума: {total_sum} грн\n"
        f"📅 Сьогодні: {today_sum} грн\n"
        f"{'─'*28}\n"
        f"👥 Всього користувачів: {total_users}\n"
        f"🆕 Нових сьогодні: {new_today}\n"
        f"🚫 Заблоковано: {banned_count}\n"
    )
    if banned_rows:
        text += f"\n🚫 Останні бани:\n"
        for r in banned_rows:
            text += f"  • ID {r[0]} — {r[1]} ({(r[2] or '')[:10]})\n"
        if banned_count > 5:
            text += f"  …та ще {banned_count - 5}. Повний список: /unban"
    await update.message.reply_text(text)

async def importdb_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid != MY_ID:
        await update.message.reply_text("⛔ Тільки для власника бота."); return
    user_states[uid] = "WAIT_DB_FILE"
    await update.message.reply_text(
        "📂 Надішліть файл бази даних (.db) у відповідь на це повідомлення.\n\n"
        "⚠️ Поточна база буде замінена! Перед заміною автоматично збережеться резервна копія.\n\n"
        "Для скасування надішліть /cancel"
    )


def reconnect_db(new_path: str, source_path: str = None):
    global conn
    with db_lock:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        for _ext in ("-wal", "-shm"):
            _p = new_path + _ext
            if os.path.exists(_p):
                try:
                    os.remove(_p)
                except Exception:
                    pass
        if source_path:
            import shutil as _shutil
            _shutil.copy2(source_path, new_path)
        conn = sqlite3.connect(new_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.commit()
        run_migrations(conn)


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    await update.message.reply_text("⏳ Створюю резервну копію бази даних...")
    try:
        import shutil, tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        with db_lock:
            src = sqlite3.connect(DB_PATH)
            dst = sqlite3.connect(tmp.name)
            src.backup(dst)
            dst.close()
            src.close()
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
        with open(tmp.name, "rb") as f:
            await context.bot.send_document(
                chat_id=uid,
                document=f,
                filename=f"bot_backup_{ts}.db",
                caption=f"🗄 Резервна копія бази даних\n📅 {ts}\n📦 Файл: bot_backup_{ts}.db"
            )
        os.remove(tmp.name)
    except Exception as e:
        await update.message.reply_text(f"❌ Помилка бекапу: {e}")


async def restartbot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid != MY_ID:
        await update.message.reply_text("⛔ Тільки для власника бота."); return
    await update.message.reply_text(
        "🔄 Перезапускаю бота...\n\n"
        "⏳ Через кілька секунд бот знову буде доступний."
    )
    import asyncio as _asyncio
    _asyncio.get_event_loop().call_later(1.5, lambda: _asyncio.ensure_future(context.application.stop()))


# ─────────────────────────────────────────────────────────────────────────────
# MIGRATION: SQLite → PostgreSQL  (owner-only)
# ─────────────────────────────────────────────────────────────────────────────

def _build_pg_create(table_name, cols_info):
    """Build a PostgreSQL CREATE TABLE from SQLite PRAGMA table_info output.
    Uses BIGINT for all INTEGER columns to accommodate Telegram IDs > 2^31."""
    pk_cols = [c[1] for c in cols_info if c[5]]
    col_defs = []
    for _cid, name, ctype, _notnull, dflt, pk in cols_info:
        t = (ctype or "TEXT").upper()
        if "INT" in t:
            base = "BIGINT"
        elif any(x in t for x in ("CHAR", "CLOB", "TEXT")):
            base = "TEXT"
        elif "BLOB" in t:
            base = "BYTEA"
        elif any(x in t for x in ("REAL", "FLOA", "DOUB")):
            base = "DOUBLE PRECISION"
        elif "BOOL" in t:
            base = "BOOLEAN"
        else:
            base = "TEXT"

        single_int_pk = (len(pk_cols) == 1 and pk and base == "BIGINT")
        if single_int_pk:
            col_defs.append(f'"{name}" BIGSERIAL PRIMARY KEY')
        else:
            d = f'"{name}" {base}'
            if pk:
                d += " NOT NULL"
            if dflt is not None and str(dflt).strip() != "":
                d += f" DEFAULT {dflt}"
            col_defs.append(d)

    if len(pk_cols) > 1:
        pk_sql = ", ".join(f'"{c}"' for c in pk_cols)
        col_defs.append(f"PRIMARY KEY ({pk_sql})")

    return f'CREATE TABLE "{table_name}" ({", ".join(col_defs)})'


def _do_migration(pg_url, sqlite_path):
    """Copy every table from SQLite to PG. Returns an HTML report string."""
    import sqlite3
    import psycopg2

    sq = sqlite3.connect(sqlite_path)
    sq_cur = sq.cursor()

    pg = psycopg2.connect(pg_url)
    pg.autocommit = False
    pg_cur = pg.cursor()

    sq_cur.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    table_names = [r[0] for r in sq_cur.fetchall()]

    report = []
    errors = []
    total_rows = 0
    tables_ok = 0

    for tname in table_names:
        sq_cur.execute(f'PRAGMA table_info("{tname}")')
        cols_info = sq_cur.fetchall()
        if not cols_info:
            continue
        columns = [c[1] for c in cols_info]
        pk_cols = [c[1] for c in cols_info if c[5]]

        try:
            pg_cur.execute(f'DROP TABLE IF EXISTS "{tname}" CASCADE')
            pg_cur.execute(_build_pg_create(tname, cols_info))
            pg.commit()
        except Exception as e:
            pg.rollback()
            errors.append(f"❌ {tname}: CREATE — {str(e)[:200]}")
            report.append(f"❌ {tname}: create failed")
            continue

        sq_cur.execute(f'SELECT * FROM "{tname}"')
        rows = sq_cur.fetchall()
        n = len(rows)

        if n == 0:
            report.append(f"✓ {tname}: 0")
            tables_ok += 1
            continue

        placeholders = ",".join(["%s"] * len(columns))
        cols_q = ",".join(f'"{c}"' for c in columns)
        insert_sql = f'INSERT INTO "{tname}" ({cols_q}) VALUES ({placeholders})'

        ok = 0
        fail = 0
        for row in rows:
            try:
                pg_cur.execute(insert_sql, tuple(row))
                ok += 1
            except Exception as e:
                pg.rollback()
                fail += 1
                if fail <= 2:
                    errors.append(f"⚠️ {tname}: {str(e)[:200]}")
                continue
        pg.commit()

        if len(pk_cols) == 1:
            pk_name = pk_cols[0]
            try:
                pg_cur.execute(
                    "SELECT pg_get_serial_sequence(%s, %s)",
                    (f'"{tname}"', pk_name)
                )
                seq_row = pg_cur.fetchone()
                seq = seq_row[0] if seq_row else None
                if seq:
                    pg_cur.execute(
                        f'SELECT setval(%s, '
                        f'COALESCE((SELECT MAX("{pk_name}") FROM "{tname}"), 0) + 1, '
                        f'false)',
                        (seq,)
                    )
                    pg.commit()
            except Exception as e:
                pg.rollback()
                errors.append(f"seq {tname}: {str(e)[:120]}")

        total_rows += ok
        tables_ok += 1
        suffix = f" ({fail} failed)" if fail else ""
        report.append(f"✓ {tname}: {ok}/{n}{suffix}")

    sq.close()
    pg.close()

    lines = [
        "✅ <b>Миграция завершена</b>",
        f"📊 Таблиц обработано: {tables_ok}/{len(table_names)}",
        f"📦 Строк перенесено: {total_rows}",
        "",
    ]
    lines.extend(report)
    if errors:
        lines.append("")
        lines.append("⚠️ Ошибки (первые 15):")
        lines.extend(errors[:15])
    return "\n".join(lines)


async def migrate_to_postgres_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid != MY_ID:
        await update.message.reply_text("⛔ Тільки для власника бота.")
        return

    if USE_POSTGRES:
        await update.message.reply_text(
            "⚠️ Бот вже працює на PostgreSQL (DATABASE_URL задано).\n"
            "Міграція не потрібна. Якщо хочеш перелити ще раз — тимчасово "
            "прибери DATABASE_URL із Variables, передеплой, запусти команду знову."
        )
        return

    pg_url = os.environ.get("PG_MIGRATION_URL", "").strip()
    if not pg_url:
        await update.message.reply_text(
            "❌ Не задано змінну <code>PG_MIGRATION_URL</code> у Variables бота.\n\n"
            "Додай її так:\n"
            "<code>PG_MIGRATION_URL=${{Postgres.DATABASE_URL}}</code>\n\n"
            "⚠️ І НЕ додавай поки що звичайну DATABASE_URL — інакше бот "
            "переключиться на порожню PG.",
            parse_mode="HTML"
        )
        return

    await update.message.reply_text(
        "⏳ Починаю міграцію SQLite → PostgreSQL.\n\n"
        "• SQLite-файл не чіпаю, дані залишаються на місці.\n"
        "• Це може зайняти кілька хвилин.\n"
        "• Дочекайся звіту."
    )

    try:
        report = await asyncio.to_thread(_do_migration, pg_url, DB_PATH)
    except Exception as e:
        logging.error(f"Migration failed: {e}", exc_info=True)
        await update.message.reply_text(f"❌ Помилка міграції: {str(e)[:500]}")
        return

    for i in range(0, len(report), 3900):
        await update.message.reply_text(report[i:i + 3900], parse_mode="HTML")

    await update.message.reply_text(
        "🎯 <b>Що робити далі:</b>\n\n"
        "1. Railway → сервіс бота → Variables.\n"
        "2. Додай <code>DATABASE_URL=${{Postgres.DATABASE_URL}}</code>.\n"
        "3. Передеплой бота.\n"
        "4. У логах має з'явитися: "
        "<code>db_compat: using PostgreSQL backend</code>.\n\n"
        "Поки DATABASE_URL не додано — бот працює на SQLite, "
        "а дані вже лежать у PG. Якщо щось піде не так — просто "
        "прибери DATABASE_URL і бот повернеться на SQLite.",
        parse_mode="HTML"
    )


async def handle_broadcast_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid): return
    if is_banned(uid): return

    if user_states.get(uid) == "WAIT_DB_FILE" and uid == MY_ID:
        doc = update.message.document
        if not doc:
            await update.message.reply_text("❌ Надішліть файл бази даних (.db)"); return
        await update.message.reply_text("⏳ Завантажую файл та перевіряю...")
        try:
            import shutil, tempfile
            tg_file = await context.bot.get_file(doc.file_id)
            tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
            tmp.close()
            await tg_file.download_to_drive(tmp.name)
            with open(tmp.name, "rb") as f:
                magic = f.read(16)
            if not magic.startswith(b"SQLite format 3"):
                os.remove(tmp.name)
                await update.message.reply_text(
                    "❌ Файл не є базою SQLite. Операцію скасовано.\n"
                    "Спробуйте ще раз — надішліть правильний .db файл."
                )
                return
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            backup_path = os.path.join(os.path.dirname(DB_PATH), f"backup_before_import_{ts}.db")
            with db_lock:
                src = sqlite3.connect(DB_PATH)
                dst = sqlite3.connect(backup_path)
                src.backup(dst)
                dst.close()
                src.close()
            reconnect_db(DB_PATH, source_path=tmp.name)
            os.remove(tmp.name)
            user_states[uid] = None
            await update.message.reply_text(
                f"✅ База даних успішно замінена!\n\n"
                f"📦 Резервна копія збережена:\n`backup_before_import_{ts}.db`\n\n"
                f"🔄 Бот переключився на нову базу.",
                parse_mode="Markdown"
            )
            logging.info(f"DB imported by owner {uid}, backup: {backup_path}")
        except Exception as e:
            await update.message.reply_text(
                f"❌ Помилка імпорту: {e}\n\n"
                f"Надішліть файл ще раз — повторювати /importdb не потрібно."
            )
            logging.error(f"DB import error: {e}")
        return

    if user_states.get(uid) == "WAIT_BROADCAST":
        user_states[uid] = "ADMIN_MODE"
        await send_broadcast(update, context, update.message)


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    if not context.args:
        await update.message.reply_text(
            "Використання: /ban <user_id> [причина]\n\n"
            "Приклад: /ban 123456789 спам\n\n"
            "User ID можна знайти командою /find або з повідомлення."
        ); return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ User ID має бути числом."); return
    if target_id == MY_ID or is_admin(target_id):
        await update.message.reply_text("❌ Не можна забанити адміна."); return
    reason = " ".join(context.args[1:]) or "без причини"
    db_exec(
        "INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
        (target_id, reason, created_at_now())
    )
    await update.message.reply_text(
        f"🚫 Користувача {target_id} заблоковано.\n"
        f"📝 Причина: {reason}\n\n"
        f"Для розблокування: /unban {target_id}"
    )
    try:
        await context.bot.send_message(
            target_id,
            i18n.tu(target_id, "banned_user", reason=reason)
        )
    except: pass


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    if not context.args:
        rows = db_query("SELECT user_id, reason, banned_at FROM banned_users ORDER BY banned_at DESC")
        if not rows:
            await update.message.reply_text("✅ Немає заблокованих користувачів."); return
        lines = ["🚫 Заблоковані користувачі:\n"]
        for r in rows:
            lines.append(f"• ID {r[0]} — {r[1]} ({(r[2] or '')[:10]})")
        lines.append(f"\nДля розблокування: /unban <user_id>")
        await update.message.reply_text("\n".join(lines)); return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ User ID має бути числом."); return
    existed = db_query_one("SELECT user_id FROM banned_users WHERE user_id=?", (target_id,))
    if not existed:
        await update.message.reply_text(f"ℹ️ Користувач {target_id} не заблокований."); return
    db_exec("DELETE FROM banned_users WHERE user_id=?", (target_id,))
    await update.message.reply_text(f"✅ Користувача {target_id} розблоковано.")
    try:
        await context.bot.send_message(
            target_id,
            i18n.tu(target_id, "unbanned_user")
        )
    except: pass


async def setprice_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    if not context.args or len(context.args) < 2:
        packs_list = "\n".join([f"• {p}" for p in list(ALL_PACKS.keys())[:10]])
        await update.message.reply_text(f"Використання: /setprice <назва_паку> <ціна>\n\nПаки:\n{packs_list}\n..."); return
    price_str = context.args[-1]
    pack_name = " ".join(context.args[:-1])
    if is_discontinued_tg_gift(pack_name) or pack_name not in ALL_PACKS:
        await update.message.reply_text(
            f"❌ {DISCONTINUED_TG_GIFT_ERROR}." if is_discontinued_tg_gift(pack_name) else f"❌ Пак '{pack_name}' не знайдено."
        ); return
    try:
        price = int(price_str)
        if price < 1: raise ValueError
    except:
        await update.message.reply_text("❌ Ціна повинна бути числом > 0"); return
    db_exec("INSERT OR REPLACE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)", (pack_name, price, created_at_now()))
    invalidate_prices_cache()
    notify_price_drops_now()
    await update.message.reply_text(f"✅ Ціна оновлена:\n{pack_name} → {price} грн")

async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    if not context.args:
        await update.message.reply_text("Використання: /find <ID замовлення або ігровий ID або @юзернейм>"); return
    query = context.args[0].strip()
    query_upper = query.upper()
    query_lower = query.lower().lstrip("@")
    orders = (
        db_query("SELECT id, user, pack, status, chat_id, player_id, amount FROM orders WHERE id=?", (query_upper,)) or
        db_query("SELECT id, user, pack, status, chat_id, player_id, amount FROM orders WHERE player_id=?", (query,)) or
        db_query("SELECT id, user, pack, status, chat_id, player_id, amount FROM orders WHERE LOWER(user)=?", (query_lower,)) or
        db_query("SELECT id, user, pack, status, chat_id, player_id, amount FROM orders WHERE id LIKE ? OR player_id LIKE ? OR LOWER(user) LIKE ?",
                 (f"%{query_upper}%", f"%{query}%", f"%{query_lower}%"))
    )
    if not orders:
        await update.message.reply_text("📭 Замовлення не знайдено."); return
    lines = []
    for o in orders[:10]:
        lines.append(f"🆔 {o[0]} | {status_text(o[3])}\n👤 {user_label(o[1], o[4])}\n🎁 {o[2]}\n🎮 ID: {o[5]}\n💵 {o[6] or '?'} грн\n")
    header = f"🔎 Знайдено: {len(orders)} замовлень\n\n" if len(orders) > 1 else "🔎 Замовлення:\n\n"
    await update.message.reply_text(header + "\n".join(lines))

async def msg_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    if not context.args:
        templates = "\n".join([f"• {item}" for item in shop_plus.QUICK_REPLIES])
        await update.message.reply_text(
            "Використання: /msg @username текст або /msg user_id текст\n\n"
            f"Швидкі шаблони:\n{templates}"
        ); return
    if len(context.args) < 2:
        await update.message.reply_text("Використання: /msg @username текст або /msg user_id текст"); return
    raw_target = str(context.args[0] or "").strip()
    text = " ".join(context.args[1:]).strip()
    target_id = resolve_message_target(raw_target)
    if target_id <= 0:
        looks_numeric = bool(
            _NUMERIC_DM_TARGET_RE.fullmatch(raw_target)
            or (
                raw_target.startswith("@")
                and _NUMERIC_DM_TARGET_RE.fullmatch(raw_target[1:].strip())
            )
        )
        if raw_target and not looks_numeric:
            await update.message.reply_text(username_not_found_error(raw_target)); return
        await update.message.reply_text("❌ Невірний user_id"); return
    result = growth_features.message_customer(target_id, text)
    if result.get("ok"):
        resolved_username = _admin_username_for_user(target_id)
        if resolved_username:
            confirm = f"✅ Повідомлення надіслано клієнту @{resolved_username} (ID {target_id})."
        else:
            confirm = f"✅ Повідомлення надіслано клієнту ID {target_id}."
        await update.message.reply_text(confirm)
    else:
        await update.message.reply_text(f"❌ {result.get('error') or 'Не вдалося надіслати'}")


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Тільки для адміна."); return
    user_states[uid] = "WAIT_BROADCAST"
    await update.message.reply_text(
        "📣 Надішли повідомлення для розсилки.\n\n"
        "Підтримуються: текст, фото, відео, GIF, стікер, голосове, документ.\n"
        "Форматування Markdown/HTML — теж працює."
    )

def _collect_broadcast_uids():
    uids = set()
    for tbl, col in [
        ("user_profile", "user_id"), ("orders", "chat_id"),
        ("referrals", "referrer_id"), ("referrals", "referred_id"),
        ("user_bonuses", "user_id"), ("user_achievements", "user_id"),
        ("user_points", "user_id"),
    ]:
        try:
            for r in db_query(f"SELECT DISTINCT {col} FROM {tbl} WHERE {col} IS NOT NULL"):
                if r[0]: uids.add(r[0])
        except: pass
    for r in db_query("SELECT user_id FROM banned_users"):
        uids.discard(r[0])
    return uids

async def send_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, src_message):
    uids = _collect_broadcast_uids()
    total = len(uids)
    status_msg = await update.message.reply_text(f"📤 Розсилка почалась...\n👥 Всього одержувачів: {total}")

    sent = 0
    failed = 0
    from_chat = src_message.chat_id
    msg_id = src_message.message_id
    for chat_id in uids:
        try:
            await context.bot.copy_message(chat_id=chat_id, from_chat_id=from_chat, message_id=msg_id)
            sent += 1
        except Exception:
            failed += 1

    await context.bot.edit_message_text(
        chat_id=update.effective_chat.id,
        message_id=status_msg.message_id,
        text=f"✅ Розсилку завершено!\n\n"
             f"👥 Всього: {total}\n"
             f"✉️ Надіслано: {sent}\n"
             f"❌ Не доставлено: {failed} (заблокували бота)"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not update.message: return
    if is_banned(uid) and not is_admin(uid):
        return
    if not _rl_allow(f"msg:{uid}", 20, 60):
        return
    if not update.message.text: return
    text = update.message.text
    if is_admin(uid) and growth_features.get_admin_message_awaiting(uid):
        if text.strip() in ("❌ Скасувати", "/cancel"):
            growth_features.cancel_admin_message(uid)
            return
        growth_features.submit_admin_message(uid, text)
        return
    if growth_features.get_refund_awaiting(uid):
        if text.strip() in ("❌ Скасувати", "/cancel"):
            growth_features.cancel_refund_request(uid)
            return
        growth_features.submit_refund_card(uid, text, username=(update.effective_user.username or ""))
        return
    if growth_features.get_referral_withdraw_awaiting(uid):
        if text.strip() in ("❌ Скасувати", "/cancel"):
            growth_features.cancel_referral_withdraw(uid)
            return
        growth_features.submit_referral_withdraw_card(uid, text, username=(update.effective_user.username or ""))
        return
    state = user_states.get(uid)
    if state == "ADMIN_MODE" and is_admin(uid) and not _admin_session_valid(uid):
        _admin_logout(uid)
        user_states[uid] = None
        await update.message.reply_text("⏰ Сесія адміна закінчилась. Введіть /admin для повторного входу.",
                                        reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
        return
    if state == "ADMIN_MODE" and is_admin(uid):
        _admin_touch(uid)

    _hidden_btn_key = None
    for _btn_key, _svc_key in list(_MAIN_KB_SERVICE_BY_BTN.items()) + list(_SHOP_KB_SERVICE_BY_BTN.items()):
        if i18n.is_btn(text, _btn_key) and is_service_hidden(_svc_key):
            _hidden_btn_key = _svc_key
            break
    if _hidden_btn_key is None and i18n.is_btn(text, "btn_rp") and is_service_hidden("rp") and is_service_hidden("rp_plus"):
        _hidden_btn_key = "rp"
    if _hidden_btn_key is None and i18n.is_btn(text, "btn_shop") and _all_shop_services_hidden():
        _hidden_btn_key = "shop"
    if _hidden_btn_key is None and text in ("🎁 120 UC Free", "🎁 60 UC Free", "🎁 30 UC Free") and is_service_hidden("bonus"):
        _hidden_btn_key = "bonus"
    if _hidden_btn_key is not None:
        await update.message.reply_text(
            service_unavailable_text(uid),
            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True),
        )
        return

    if i18n.is_btn(text, "btn_policy"):
        await policy_command(update, context); return

    if i18n.is_btn(text, "btn_miniapp"):
        webapp_url = get_miniapp_url()
        lang = i18n.get_user_lang(uid)
        if webapp_url:
            await update.message.reply_text(
                i18n.t(lang, "miniapp_open"),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(i18n.t(lang, "btn_miniapp"), web_app=WebAppInfo(url=webapp_url))
                ]])
            )
        else:
            await update.message.reply_text(i18n.t(lang, "miniapp_unavailable"))
        return

    if i18n.is_btn(text, "btn_lang"):
        await language_command(update, context); return

    if growth_features.get_review_pending(uid):
        result = growth_features.save_order_review(uid, text, username=(update.effective_user.username or ""))
        if result.get("retry"):
            return
        user_states[uid] = None
        if not result.get("ok"):
            await update.message.reply_text(f"❌ {i18n.localize_user_text(result.get('error') or i18n.tu(uid, 'review_save_fail'), user_id=uid)}")
        elif int(result.get("rating") or 0) == 5:
            shop_plus.maybe_offer_review_channel_post(result.get("order_id"), 5, text)
        if result.get("ok") and grant_review_discount_for_review(uid, result.get("order_id")):
            await update.message.reply_text(i18n.tu(uid, "review_discount_granted"))
        return

    if state == "WAIT_REVIEW":
        user_states[uid] = None
        user_name = f"@{update.effective_user.username}" if update.effective_user.username else "Анонім"
        db_exec("INSERT INTO reviews (user, text) VALUES (?, ?)", (user_name, text))
        plain_granted = grant_review_discount_for_review(uid)
        await update.message.reply_text(i18n.tu(uid, "review_saved_plain"), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
        if plain_granted:
            await update.message.reply_text(i18n.tu(uid, "review_discount_granted"))
        return

    if state == "WAIT_DONATE_CUSTOM":
        user_states[uid] = None
        try:
            amount = int(text.strip().replace(" ", "").replace(",", ""))
            if amount < 5 or amount > 50000:
                raise ValueError
        except (ValueError, TypeError):
            await update.message.reply_text(i18n.tu(uid, "donate_bad_amount"),
                                            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
            return
        stars_amount = max(1, round(amount * 0.5))
        btns = InlineKeyboardMarkup([
            [InlineKeyboardButton(i18n.tu(uid, "donate_card"), callback_data=f"donate_card_{amount}")],
            [InlineKeyboardButton(i18n.tu(uid, "donate_stars", stars=stars_amount), callback_data=f"donate_stars_{amount}")],
            [InlineKeyboardButton(i18n.tu(uid, "btn_back"), callback_data="donate_back")],
        ])
        await update.message.reply_text(
            i18n.tu(uid, "donate_pick", amount=amount),
            reply_markup=btns, parse_mode="Markdown"
        )
        return

    if state == "WAIT_BROADCAST" and is_admin(uid):
        user_states[uid] = "ADMIN_MODE"
        await send_broadcast(update, context, update.message)
        return

    if state == "WAIT_PROMO_CODE":
        user_states[uid] = None
        code = text.upper().strip().replace(" ", "")
        kb = ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)
        already = db_query_one("SELECT 1 FROM used_promo_codes WHERE user_id=? AND code=?", (uid, code))
        if already:
            await update.message.reply_text(i18n.tu(uid, "promo_used"), reply_markup=kb); return
        promo = db_query_one("SELECT bonus_type, bonus_value, uses_left, total_uses, secret, min_uc, max_uc FROM promo_codes WHERE code=?", (code,))
        if not promo:
            await update.message.reply_text(i18n.tu(uid, "promo_missing"), reply_markup=kb); return
        bonus_type, bonus_value, uses_left, total_uses, is_secret, promo_min_uc, promo_max_uc = promo
        if uses_left is not None and uses_left != -1 and uses_left <= 0:
            await update.message.reply_text(i18n.tu(uid, "promo_exhausted"), reply_markup=kb); return
        was_limited = uses_left is not None and uses_left != -1
        try:
            db_exec("INSERT INTO used_promo_codes (user_id, code) VALUES (?,?)", (uid, code))
        except Exception:
            if db_query_one("SELECT 1 FROM used_promo_codes WHERE user_id=? AND code=?", (uid, code)):
                await update.message.reply_text(i18n.tu(uid, "promo_used"), reply_markup=kb); return
            raise
        if was_limited:
            cur = db_exec(
                "UPDATE promo_codes SET uses_left = uses_left - 1 WHERE code=? AND uses_left > 0",
                (code,),
            )
            if _exec_rowcount(cur) != 1:
                db_exec("DELETE FROM used_promo_codes WHERE user_id=? AND code=?", (uid, code))
                await update.message.reply_text(i18n.tu(uid, "promo_exhausted"), reply_markup=kb); return
        if bonus_type.startswith("points_"):
            pts = int(bonus_type.split("_")[1])
            add_points(uid, pts, f"Промокод {code}")
        else:
            db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, used, created_at) VALUES (?,?,?,?,?,0,?)",
                    (uid, bonus_type, bonus_value or 1, promo_min_uc or 0, promo_max_uc or 0, created_at_now()))
        if is_secret:
            grant_achievement(uid, "secret_seeker")
        if was_limited:
            grant_achievement(uid, "precise")
        check_achievements(uid)
        if bonus_type.startswith("discount_custom_"):
            try: pct = int(bonus_type.split("_")[2])
            except: pct = 0
            bonus_name = _custom_discount_bonus_name(pct, promo_min_uc, promo_max_uc)
        elif bonus_type.startswith("points_"):
            bonus_name = f"🪙 {int(bonus_type.split('_')[1])} балів"
        else:
            bonus_name = BONUS_TYPES.get(bonus_type, bonus_type)
        invalidate_user_read_cache(uid)
        await update.message.reply_text(i18n.tu(uid, "promo_ok", bonus=i18n.localize_user_text(bonus_name, user_id=uid)), reply_markup=kb)
        return

    if isinstance(state, dict) and state.get("step") == "WAIT_PROMO_CODE_NAME" and is_admin(uid):
        code = text.upper().strip().replace(" ", "")
        if not code:
            await update.message.reply_text("❌ Введіть назву промокоду:"); return
        user_states[uid] = {"step": "WAIT_PROMO_BONUS", "code": code}
        btns = [[InlineKeyboardButton(desc, callback_data=f"promo_bonus_{btype}")] for btype, desc in BONUS_TYPES.items()]
        await update.message.reply_text(f"🎁 Промокод: *{code}*\nОберіть тип бонусу:", reply_markup=InlineKeyboardMarkup(btns), parse_mode="Markdown")
        return

    if isinstance(state, dict) and state.get("step") == "WAIT_PROMO_USES" and is_admin(uid):
        cleaned = re.sub(r"[^0-9]", "", text)
        if not cleaned:
            await update.message.reply_text("❌ Введіть число:"); return
        uses = int(cleaned)
        if uses < 1 or uses > 1000000:
            await update.message.reply_text("❌ Число від 1 до 1000000:"); return
        code = state["code"]
        bonus_type = state["bonus_type"]
        db_exec("INSERT OR REPLACE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
                (code, bonus_type, 0, uses, uses, created_at_now()))
        db_exec("DELETE FROM used_promo_codes WHERE code=?", (code,))
        user_states[uid] = None
        bonus_name = BONUS_TYPES.get(bonus_type, bonus_type)
        await update.message.reply_text(f"✅ Промокод *{code}* створено!\n🎁 Бонус: {bonus_name}\n🔢 Активацій: {uses}", parse_mode="Markdown")
        return

    if is_admin(uid):
        if "Замовлення" in text:
            orders = db_query("SELECT id, user, pack, player_id, chat_id FROM orders WHERE status='pending'")
            if not orders:
                await update.message.reply_text("📭 Немає замовлень."); return
            for o in orders:
                btns = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data=f"ok_{o[0]}"), InlineKeyboardButton("❌ Відхилити", callback_data=f"no_{o[0]}")]])
                await update.message.reply_text(f"📦 {o[2]}\n👤 {user_label(o[1], o[4])}\n🎮 ID: `{o[3]}`\n🆔 `{o[0]}`", reply_markup=btns)
            return
        if "Відгуки" in text:
            id_col = _reviews_id_column()
            revs = db_query(f"SELECT {id_col}, user, text FROM reviews ORDER BY {id_col} DESC LIMIT 15")
            if not revs:
                await update.message.reply_text("🌟 Відгуків немає."); return
            await update.message.reply_text(f"🌟 ОСТАННІ ВІДГУКИ ({len(revs)}):")
            for r in revs:
                del_btn = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Видалити", callback_data=f"delrev_{r[0]}")]])
                await update.message.reply_text(f"👤 {r[1]}:\n{r[2]}", reply_markup=del_btn)
            return
        if "Статистика" in text:
            done_count = db_query_one("SELECT COUNT(*) FROM orders WHERE status='done'")[0]
            canceled_count = db_query_one("SELECT COUNT(*) FROM orders WHERE status='canceled'")[0]
            total_sum = get_done_sum()
            today_sum = get_done_sum(today_only=True)
            total_users = db_query_one("SELECT COUNT(DISTINCT user_id) FROM user_profile")[0] or 0
            await update.message.reply_text(f"📊 Статистика:\n✅ Виконано: {done_count}\n❌ Відхилено: {canceled_count}\n💰 Загальна сума: {total_sum} грн\n📅 Сьогодні: {today_sum} грн\n👥 Всього користувачів: {total_users}")
            return
        if "Промокоди" in text:
            codes = db_query("SELECT code, bonus_type, uses_left, total_uses FROM promo_codes ORDER BY code")
            inline_btns = []
            msg = "🎁 ПРОМОКОДИ:\n\n"
            if codes:
                for code, btype, ul, tu in codes:
                    msg += f"• {code} — {BONUS_TYPES.get(btype, btype)}\n  🔢 {uses_left_label(ul, tu)}\n\n"
                    inline_btns.append([InlineKeyboardButton(f"🗑 Видалити {code}", callback_data=f"promo_del_{code}")])
            else:
                msg += "Активних промокодів немає.\n"
            inline_btns.append([InlineKeyboardButton("➕ Створити промокод", callback_data="promo_create")])
            await update.message.reply_text(msg, reply_markup=InlineKeyboardMarkup(inline_btns))
            return
        if "Вийти" in text:
            user_states[uid] = None
            await update.message.reply_text("Головне меню", reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
            return

    if i18n.is_btn(text, "btn_admin"):
        await admin_panel(update, context); return

    if state == "WAIT_PASS":
        ok, err_msg = _tg_admin_check(uid, text)
        username = update.effective_user.username or str(uid)
        if ok:
            otp = _generate_otp()
            _admin_otp[uid] = {"code": otp, "expires_at": time.time() + ADMIN_OTP_TTL}
            user_states[uid] = "WAIT_2FA"
            logging.warning(f"[SECURITY] Admin password OK, 2FA sent: uid={uid} @{username}")
            try:
                await context.bot.send_message(MY_ID, f"🔐 Спроба входу в адмін!\n👤 @{username} (ID: {uid})\n\n2FA код: <b>{otp}</b>\nДійсний 5 хвилин.", parse_mode="HTML")
            except Exception:
                pass
            await update.message.reply_text("✅ Пароль вірний!\n🔐 Введіть 2FA код який щойно прийшов власнику бота:", reply_markup=ReplyKeyboardRemove())
        else:
            user_states[uid] = None
            try:
                await context.bot.send_message(MY_ID, f"⚠️ Невдала спроба входу в адмін\n👤 @{username} (ID: {uid})\n{err_msg}")
            except Exception:
                pass
            await update.message.reply_text(err_msg, reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
        return

    if state == "WAIT_2FA":
        username = update.effective_user.username or str(uid)
        otp_data = _admin_otp.get(uid)
        if not otp_data or time.time() > otp_data["expires_at"]:
            _admin_otp.pop(uid, None)
            user_states[uid] = None
            await update.message.reply_text("⏰ 2FA код прострочений. Почніть заново /admin.", reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
            return
        if _hmac_mod.compare_digest(str(text).strip(), str(otp_data["code"])):
            _admin_otp.pop(uid, None)
            user_states[uid] = "ADMIN_MODE"
            _admin_touch(uid)
            log_admin_action(uid, "LOGIN", f"@{username}")
            logging.warning(f"[SECURITY] Admin 2FA passed, logged in: uid={uid} @{username}")
            try:
                await context.bot.send_message(MY_ID, f"✅ Вхід в адмін-панель підтверджено 2FA\n👤 @{username} (ID: {uid})")
            except Exception:
                pass
            await update.message.reply_text("✅ Доступ надано!", reply_markup=ReplyKeyboardMarkup(ADMIN_KB, resize_keyboard=True))
        else:
            user_states[uid] = None
            _admin_otp.pop(uid, None)
            logging.warning(f"[SECURITY] Wrong 2FA code: uid={uid} @{username}")
            try:
                await context.bot.send_message(MY_ID, f"❌ Невірний 2FA код\n👤 @{username} (ID: {uid})")
            except Exception:
                pass
            await update.message.reply_text("❌ Невірний код. Почніть заново /admin.", reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
        return

    if i18n.is_btn(text, "btn_shop"):
        await update.message.reply_text(i18n.tu(uid, "shop_choose_cat"), reply_markup=get_shop_kb(uid)); return

    if i18n.is_btn(text, "btn_back"):
        await update.message.reply_text(i18n.tu(uid, "main_menu"), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_stars"):
        msg = i18n.tu(uid, "stars_intro")
        for p in STARS_PACKAGES:
            msg += f"• {p['label']}\n"
        buttons = [[InlineKeyboardButton(p["label"], callback_data=f"stars_buy_{p['id']}")] for p in STARS_PACKAGES]
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons)); return

    if i18n.is_btn(text, "btn_top"):
        rows = db_query(
            f"SELECT MAX(user) as user, chat_id, SUM({sql_amount_int('amount')}) as total "
            "FROM orders WHERE status='done' GROUP BY chat_id ORDER BY total DESC LIMIT 10"
        )
        if not rows:
            await update.message.reply_text(i18n.tu(uid, "top_empty")); return
        medals = ["🥇", "🥈", "🥉"] + ["🏅"] * 7
        msg = i18n.tu(uid, "top_title")
        for i, (user, cid, total) in enumerate(rows):
            name = user_label(user, cid)
            msg += f"{medals[i]} {name} — {total} грн\n"
        await update.message.reply_text(msg); return

    if i18n.is_btn(text, "btn_achs"):
        await achievements_command(update, context); return

    if i18n.is_btn(text, "btn_promo"):
        user_states[uid] = "WAIT_PROMO_CODE"
        await update.message.reply_text(i18n.tu(uid, "promo_prompt"), reply_markup=ReplyKeyboardRemove()); return

    if i18n.is_btn(text, "btn_referral"):
        bot_username = context.bot.username
        ref_link = f"https://t.me/{bot_username}?start=ref_{uid}"
        stats = growth_features.get_referral_stats(uid)
        settings = growth_features.growth_public_settings()
        rules = i18n.tu(
            uid, "ref_rules",
            max_orders=int(settings["referral_max_orders"]),
            margin_pct=f"{settings['referral_margin_pct']:g}",
            max_uah=f"{settings['referral_max_uah']:g}",
            min_withdraw=f"{settings['referral_min_withdraw_uah']:g}",
        )
        msg = i18n.tu(
            uid, "ref_screen",
            link=ref_link,
            invited=stats["invited_count"],
            balance=f"{stats['balance_uah']:.2f}",
            earned=f"{stats['total_earned_uah']:.2f}",
            rules=rules,
        )
        markup = None
        if stats.get("can_withdraw"):
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tu(uid, "ref_withdraw"), callback_data="ref_withdraw_start")]])
        await update.message.reply_text(msg, reply_markup=markup); return

    if i18n.is_btn(text, "btn_buy_uc"):
        await update.message.reply_text(i18n.tu(uid, "choose_pack"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in PACKS.keys()], resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_prime"):
        await update.message.reply_text(i18n.tu(uid, "choose_prime"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in PRIME_PACKS.keys()], resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_prime_plus"):
        await update.message.reply_text(i18n.tu(uid, "choose_prime_plus"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in PRIME_PLUS_PACKS.keys()], resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_rp"):
        _rp_visible = [p for p in RP_PACKS.keys() if not hidden_service_for_packs([p])]
        await update.message.reply_text(i18n.tu(uid, "choose_rp"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in _rp_visible], resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_bonus_pass"):
        await update.message.reply_text(i18n.tu(uid, "choose_bonus_pass"), reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in BONUS_PASS_PACKS.keys()], resize_keyboard=True)); return

    if i18n.is_btn(text, "btn_rise"):
        await update.message.reply_text(
            i18n.tu(uid, "rise_intro"),
            reply_markup=ReplyKeyboardMarkup([[dynamic_label(p)] for p in RISE_PACKS.keys()], resize_keyboard=True),
            parse_mode="Markdown"
        ); return

    if text == "🎁 Старі подарки Telegram" or is_discontinued_tg_gift(text):
        await update.message.reply_text(
            f"❌ {DISCONTINUED_TG_GIFT_ERROR}.",
            reply_markup=get_shop_kb(uid),
        )
        return

    if i18n.is_btn(text, "btn_donate"):
        btns = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"💳 {a} грн", callback_data=f"donate_amount_{a}") for a in DONATE_AMOUNTS[:3]],
             [InlineKeyboardButton(f"💳 {a} грн", callback_data=f"donate_amount_{a}") for a in DONATE_AMOUNTS[3:]],
             [InlineKeyboardButton(i18n.tu(uid, "donate_custom"), callback_data="donate_custom")]]
        )
        await update.message.reply_text(
            i18n.tu(uid, "donate_intro"),
            reply_markup=btns, parse_mode="Markdown"
        )
        return

    if i18n.is_btn(text, "btn_support"):
        await support_command(update, context); return

    if i18n.is_btn(text, "btn_orders"):
        await history_command(update, context); return

    if i18n.is_btn(text, "btn_policy"):
        await policy_command(update, context); return

    if i18n.is_btn(text, "btn_calc"):
        await calc_command(update, context); return

    if state == "WAIT_CALC_BUDGET":
        raw = text.replace(" ", "").replace(",", "").replace("грн", "").replace("₴", "")
        if not raw.isdigit():
            await update.message.reply_text(i18n.tu(uid, "calc_need_number"), parse_mode="Markdown"); return
        budget = int(raw)
        if budget < 1 or budget > 500000:
            await update.message.reply_text(i18n.tu(uid, "calc_range")); return
        user_states[uid] = None
        await update.message.reply_text(
            format_calc_result(budget, i18n.get_user_lang(uid)),
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)
        ); return

    if text in ("🎁 120 UC Free", "🎁 60 UC Free", "🎁 30 UC Free"):
        bt = "free_uc_120" if "120" in text else ("free_uc_60" if "60" in text else "free_uc_30")
        uc = 120 if "120" in text else (60 if "60" in text else 30)
        bonus = db_query_one("SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=? AND used=0 LIMIT 1", (uid, bt))
        if not bonus:
            await update.message.reply_text(i18n.tu(uid, "bonus_unavailable"), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)); return
        user_states[uid] = {"step": "FREE_UC_ID", "bonus_id": bonus[0], "uc": uc, "bt": bt}
        await update.message.reply_text(i18n.tu(uid, "enter_game_id_uc", uc=uc), reply_markup=ReplyKeyboardRemove()); return

    _matched_pack = label_to_pack_key(text)
    if _matched_pack:
        if hidden_service_for_packs([_matched_pack]):
            user_states[uid] = None
            await update.message.reply_text(
                service_unavailable_text(uid),
                reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True),
            ); return
        price = get_effective_price(_matched_pack)
        user_states[uid] = {"pack": _matched_pack, "step": "ID", "price": price}
        await update.message.reply_text(i18n.tu(uid, "enter_game_id"), reply_markup=ReplyKeyboardRemove()); return

    if isinstance(state, dict) and state.get("step") == "TICKET_MSG":
        msg_text = text.strip()
        if len(msg_text) < 3:
            await update.message.reply_text(i18n.tu(uid, "ticket_short")); return
        if len(msg_text) > 1000:
            await update.message.reply_text(i18n.tu(uid, "ticket_long")); return
        category = state.get("category", "Інше")
        uname = update.effective_user.username or ""
        open_count = db_query_one("SELECT COUNT(*) FROM tickets WHERE user_id=? AND status='open'", (uid,))
        if open_count and open_count[0] >= 5:
            await update.message.reply_text(i18n.tu(uid, "ticket_too_many"),
                                             reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
            user_states[uid] = None; return
        cur = db_exec("INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
                      (uid, uid, uname, category, msg_text, "open", created_at_now()))
        tid = cur.lastrowid
        db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                (tid, "user", msg_text, created_at_now()))
        _notify_admin_ticket(tid, uid, uname, category, msg_text)
        user_states[uid] = None
        await update.message.reply_text(
            i18n.tu(uid, "ticket_created", tid=tid),
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)
        ); return

    if isinstance(state, dict) and state.get("step") == "TICKET_REPLY":
        if not is_admin(uid):
            user_states[uid] = None; return
        reply_text = text.strip()
        ticket_id = state.get("ticket_id")
        ticket_user_id = state.get("ticket_user_id")
        ticket = db_query_one("SELECT category FROM tickets WHERE id=?", (ticket_id,))
        if ticket:
            db_exec("UPDATE tickets SET admin_reply=?, status='answered', replied_at=? WHERE id=?",
                    (reply_text, created_at_now(), ticket_id))
            db_exec("INSERT INTO ticket_messages (ticket_id, sender, message, created_at) VALUES (?,?,?,?)",
                    (ticket_id, "admin", reply_text, created_at_now()))
            try:
                await context.bot.send_message(ticket_user_id,
                    i18n.tu(ticket_user_id, "ticket_reply_user", tid=ticket_id, category=ticket[0], reply=reply_text),
                    parse_mode="Markdown")
            except Exception as e:
                logging.warning(f"ticket reply send error: {e}")
        user_states[uid] = None
        await update.message.reply_text(f"✅ Відповідь надіслано на тікет #{ticket_id}!"); return

    if isinstance(state, dict) and state.get("step") == "FREE_UC_ID":
        state["game_id"] = text
        state["step"] = "FREE_UC_NICK"
        await update.message.reply_text(i18n.tu(uid, "enter_nick"), reply_markup=ReplyKeyboardRemove()); return

    if isinstance(state, dict) and state.get("step") == "FREE_UC_NICK":
        game_id = state["game_id"]
        nick = text.strip()
        bonus_id = state["bonus_id"]
        uc = state.get("uc", 60)
        bt = state.get("bt", "free_uc_60")
        _claim_cur = db_exec("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0", (bonus_id,))
        if _exec_rowcount(_claim_cur) != 1:
            user_states[uid] = None
            await update.message.reply_text(i18n.tu(uid, "bonus_unavailable"), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)); return
        oid = str(uuid.uuid4()).replace("-", "")[:12].upper()
        db_exec("INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment, player_nick) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (oid, update.effective_user.username, f"🎁 {uc} UC Free (бонус)", "pending", uid, game_id, created_at_now(), 0, "bonus", nick or None))
        if MY_ID != 0:
            try:
                nick_line = f"\n🪪 Нік: {nick}" if nick else ""
                btns = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Надіслано", callback_data=f"ok_{oid}"), InlineKeyboardButton("❌ Відхилити", callback_data=f"no_{oid}")]])
                await context.bot.send_message(MY_ID, f"🎁 БЕЗКОШТОВНІ UC!\n🆔 {oid}\n👤 {user_label(update.effective_user.username, uid)}\n🎮 ID: {game_id}{nick_line}\n💵 {uc} UC (безкоштовно)", reply_markup=btns)
            except: pass
        user_states[uid] = None
        await update.message.reply_text(i18n.tu(uid, "free_uc_accepted", uc=uc), reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True))
        return

    if isinstance(state, dict) and state.get("step") == "ID":
        state["pid"] = text
        state["step"] = "NICK"
        await update.message.reply_text(i18n.tu(uid, "enter_nick")); return

    if isinstance(state, dict) and state.get("step") == "NICK":
        state["nick"] = text.strip()
        state["step"] = "OK"
        await update.message.reply_text(
            i18n.tu(uid, "confirm_ok", pack=dynamic_label(state['pack']), pid=state['pid'], nick=state['nick'])
        ); return

    if isinstance(state, dict) and state.get("step") == "OK" and text.upper() in ["ОК", "OK"]:
        pack = state["pack"]
        if hidden_service_for_packs([pack]):
            user_states[uid] = None
            await update.message.reply_text(
                service_unavailable_text(uid),
                reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True),
            ); return
        pid = state["pid"]
        nick = state.get("nick", "")
        price = get_effective_price(pack)
        disc_pct, disc_src, disc_id = get_user_discount(uid, pack)
        quote = shop_plus.quote_pubg_order(uid, [pack], disc_pct)
        final_price = int(quote.get("final_price") or price)

        oid = str(uuid.uuid4()).replace("-", "")[:12].upper()
        db_exec("INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment, player_nick) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (oid, update.effective_user.username, pack, "pending", uid, pid, created_at_now(), final_price, "card", nick or None))

        if disc_pct and disc_src in ("promo", "ref", "review"):
            _disc_ok, _disc_bonus_id, _disc_ref = _consume_checkout_discount(disc_pct, disc_src, disc_id)
            if not _disc_ok:
                # Lost a race with a concurrent checkout that already used this discount:
                # re-price this order without it instead of granting the discount twice.
                logging.warning(f"[SECURITY] Bot checkout discount already consumed: uid={uid} order={oid}")
                final_price = int(shop_plus.quote_pubg_order(uid, [pack], 0).get("final_price") or price)
                db_exec("UPDATE orders SET amount=? WHERE id=?", (final_price, oid))
                disc_pct = 0
            elif disc_src == "review":
                try:
                    db_exec("UPDATE orders SET review_discount_used=1 WHERE id=?", (oid,))
                except Exception as review_mark_exc:
                    logging.warning(f"review discount mark failed for {oid}: {review_mark_exc}")

        update_user_profile(uid, username=(update.effective_user.username or None))

        nick_line = f"\n🪪 Нік: *{nick}*" if nick else ""
        price_text = i18n.tu(uid, "amount_line", amount=final_price)
        stacked_pct = int(quote.get("discount_pct") or 0) or shop_plus.stacked_discount_pct(quote.get("vip_pct"), disc_pct)
        if stacked_pct:
            price_text += i18n.tu(uid, "discount_note", pct=stacked_pct, was=price)

        if MY_ID != 0:
            try:
                btns = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data=f"ok_{oid}"), InlineKeyboardButton("❌ Відхилити", callback_data=f"no_{oid}")]])
                vip_badge = shop_plus.vip_badge_for_user(uid)
                vip_line = f"{vip_badge}\n" if vip_badge else ""
                await context.bot.send_message(MY_ID,
                    f"💰 ОПЛАТА (Bot)!\n{vip_line}🆔 {oid}\n👤 {user_label(update.effective_user.username, uid)}\n🎁 {dynamic_label(pack)}\n🎮 ID: {pid}{nick_line.replace('*','')}\n💵 Сума: {final_price} грн",
                    reply_markup=btns)
                db_exec("UPDATE orders SET notified_admin=1 WHERE id=?", (oid,))
            except: pass

        btn = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tu(uid, "i_paid"), callback_data=f"paid_{oid}")]])
        await update.message.reply_text(
            i18n.tu(uid, "pay_card", card=PAYMENT_CARD, price=price_text),
            reply_markup=btn, parse_mode="Markdown"
        )
        user_states[uid] = None
        return

    if state is not None:
        await update.message.reply_text(
            i18n.tu(uid, "need_answer"),
            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)
        )
        return

    if not is_admin(uid):
        await update.message.reply_text(
            i18n.tu(uid, "unknown_cmd"),
            reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True)
        )


async def _edit_cb_message(q, text, reply_markup=None, parse_mode=None):
    msg = getattr(q, "message", None)
    if msg and (getattr(msg, "photo", None) or getattr(msg, "document", None)):
        await q.edit_message_caption(caption=text, reply_markup=reply_markup, parse_mode=parse_mode)
        return
    await q.edit_message_text(text=text, reply_markup=reply_markup, parse_mode=parse_mode)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data if q else ""
    _cb_hidden_key = None
    if data.startswith("stars_buy_") and is_service_hidden("stars_points"):
        _cb_hidden_key = "stars_points"
    elif (data.startswith("donate_amount_") or data.startswith("donate_card_") or data.startswith("donate_stars_") or data == "donate_custom") and is_service_hidden("donate"):
        _cb_hidden_key = "donate"
    elif data == "ref_withdraw_start" and is_service_hidden("referral"):
        _cb_hidden_key = "referral"
    if _cb_hidden_key and q is not None:
        try:
            await q.answer(service_unavailable_text(q.from_user.id), show_alert=True)
        except Exception:
            pass
        return
    if data.startswith("giftbuy_"):
        uid = q.from_user.id
        amount = gift_certificates.normalize_amount(data.split("_", 1)[1])
        if not amount:
            await q.answer(i18n.tu(uid, "gift_bad_amount"), show_alert=True); return
        lang = i18n.get_user_lang(uid)
        stars = gift_certificates.stars_for_uah(amount, get_effective_stars_rate())
        btns = InlineKeyboardMarkup([
            [InlineKeyboardButton(i18n.t(lang, "gift_pay_card"), callback_data=f"giftcard_{amount}")],
            [InlineKeyboardButton(i18n.t(lang, "gift_pay_crypto_gram"), callback_data=f"giftgram_{amount}")],
            [InlineKeyboardButton(i18n.t(lang, "gift_pay_crypto_usdt"), callback_data=f"giftusdt_{amount}")],
        ])
        await q.edit_message_text(i18n.t(lang, "gift_pick_pay", amount=amount), reply_markup=btns)
        return

    if data.startswith("giftcard_") or data.startswith("giftgram_") or data.startswith("giftusdt_") or data.startswith("giftstars_"):
        uid = q.from_user.id
        kind, amount_raw = data.split("_", 1)
        amount = gift_certificates.normalize_amount(amount_raw)
        if not amount:
            await q.answer(i18n.tu(uid, "gift_bad_amount"), show_alert=True); return
        payload = {"amount_uah": amount, "username": q.from_user.username or ""}
        if kind == "giftcard":
            payload["payment_method"] = "card"
        elif kind == "giftgram":
            payload["payment_method"] = "crypto_gram"
        elif kind == "giftusdt":
            payload["payment_method"] = "crypto_usdt_ton"
        else:
            payload["payment_method"] = "stars"
        created, err = _create_gift_cert_order(uid, q.from_user.username or "", payload)
        if err:
            await q.edit_message_text(f"❌ {err}"); return
        try:
            _notify_admin_order(created["order_id"], created["pack"], str(uid), created["amount_uah"], uid, q.from_user.username or "")
        except Exception:
            pass
        lang = i18n.get_user_lang(uid)
        if kind == "giftstars":
            stars = created["stars"]
            try:
                await context.bot.send_invoice(
                    chat_id=uid,
                    title=f"Сертифікат {amount} грн",
                    description=f"Подарунковий сертифікат на {amount} грн",
                    payload=f"gift_cert_{created['order_id']}_{uid}",
                    provider_token="",
                    currency="XTR",
                    prices=[LabeledPrice(f"Сертифікат {amount} грн", int(stars))],
                )
                await q.edit_message_text(i18n.t(lang, "gift_stars_sent", stars=stars))
            except Exception as exc:
                await q.edit_message_text(i18n.t(lang, "gift_stars_fail", error=str(exc)[:120]))
            return
        if kind == "giftcard":
            card = _monobank_checkout_card()
            btn = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.t(lang, "gift_i_paid"), callback_data=f"paid_{created['order_id']}")]])
            await q.edit_message_text(
                i18n.t(lang, "gift_card_pay", amount=amount, card=card.get("card_number") or PAYMENT_CARD, order_id=created["order_id"]),
                reply_markup=btn,
            )
            return
        crypto = created.get("crypto_payment") or {}
        btn = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.t(lang, "gift_i_paid"), callback_data=f"paid_{created['order_id']}")]])
        await q.edit_message_text(
            i18n.t(
                lang, "gift_crypto_pay",
                amount=crypto.get("amount") or "",
                currency=crypto.get("currency") or "",
                wallet=crypto.get("wallet_address") or "",
                memo=crypto.get("memo") or created["order_id"],
                order_id=created["order_id"],
            ),
            reply_markup=btn,
        )
        return

    if data.startswith("setlang:"):
        lang = data.split(":", 1)[1]
        uid = q.from_user.id
        if not i18n.is_supported_lang(lang):
            try:
                await q.answer("Invalid language", show_alert=True)
            except Exception:
                pass
            return
        saved = i18n.set_user_lang(uid, lang)
        try:
            await q.answer(i18n.t(saved, "lang_saved", lang_name=i18n.lang_name(saved)))
        except Exception:
            pass
        try:
            await context.bot.send_message(
                uid,
                i18n.t(saved, "lang_saved", lang_name=i18n.lang_name(saved)),
                reply_markup=ReplyKeyboardMarkup(get_main_kb(uid), resize_keyboard=True),
            )
        except Exception:
            pass
        return
    if data.startswith("chpost_order:"):
        if not is_admin(q.from_user.id):
            return
        order_id = data.split(":", 1)[1]
        result = shop_plus.publish_completed_order(order_id)
        try:
            await q.answer(result.get("message") or result.get("error") or "Готово", show_alert=not result.get("ok"))
        except Exception:
            pass
        return
    if data.startswith("chpost_review:"):
        if not is_admin(q.from_user.id):
            return
        order_id = data.split(":", 1)[1]
        result = shop_plus.publish_five_star_review(order_id)
        try:
            await q.answer(result.get("message") or result.get("error") or "Готово", show_alert=not result.get("ok"))
        except Exception:
            pass
        return

    q = update.callback_query
    await q.answer()
    data = q.data

    if data.startswith("msg_user:"):
        if not is_admin(q.from_user.id):
            return
        parts = data.split(":")
        target_id = _parse_int(parts[1] if len(parts) > 1 else 0, 0) or 0
        order_id = parts[2] if len(parts) > 2 else ""
        growth_features.start_admin_message_prompt(q.from_user.id, target_id, order_id or None)
        return

    if data == "msg_cancel":
        if not is_admin(q.from_user.id):
            return
        growth_features.cancel_admin_message(q.from_user.id)
        return

    if data == "ref_withdraw_start":
        result = growth_features.start_referral_withdraw(q.from_user.id)
        if not result.get("ok"):
            try:
                await context.bot.send_message(q.from_user.id, f"❌ {i18n.localize_user_text(result.get('error') or i18n.tu(q.from_user.id, 'withdraw_fail'), user_id=q.from_user.id)}")
            except Exception:
                pass
        return

    if data == "ref_withdraw_cancel":
        growth_features.cancel_referral_withdraw(q.from_user.id)
        return

    if data.startswith("ref_withdraw_paid_"):
        withdraw_id = _parse_int(data[len("ref_withdraw_paid_"):], 0) or 0
        result = growth_features.complete_referral_withdraw(q.from_user.id, withdraw_id)
        if result.get("forbidden"):
            return
        try:
            await q.edit_message_text(result.get("message") or result.get("error") or "Готово")
        except Exception:
            pass
        return

    if data.startswith("ref_withdraw_reject_"):
        withdraw_id = _parse_int(data[len("ref_withdraw_reject_"):], 0) or 0
        result = growth_features.reject_referral_withdraw(q.from_user.id, withdraw_id)
        if result.get("forbidden"):
            return
        try:
            await q.edit_message_text(result.get("message") or result.get("error") or "Готово")
        except Exception:
            pass
        return

    if data.startswith("refund_req:"):
        order_id = data.split(":", 1)[1]
        result = growth_features.start_refund_request(q.from_user.id, order_id)
        if not result.get("ok"):
            try:
                await context.bot.send_message(q.from_user.id, f"❌ {i18n.localize_user_text(result.get('error') or i18n.tu(q.from_user.id, 'refund_fail'), user_id=q.from_user.id)}")
            except Exception:
                pass
        return

    if data == "refund_cancel":
        growth_features.cancel_refund_request(q.from_user.id)
        return

    if data.startswith("refund_done:"):
        order_id = data.split(":", 1)[1]
        result = growth_features.complete_refund(q.from_user.id, order_id)
        if result.get("forbidden"):
            return
        if result.get("ok"):
            # A completed refund closes a pending order; give back any gift balance held for it (idempotent).
            try:
                st_row = db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
                if st_row and str(st_row[0] or "") == "refunded":
                    _refund_gift_hold(order_id)
            except Exception as gift_refund_exc:
                logging.warning("gift refund after completed refund failed for %s: %s", order_id, gift_refund_exc)
        try:
            await q.edit_message_text(result.get("message") or result.get("error") or "Готово")
        except Exception:
            pass
        return

    if data.startswith("refund_reject:"):
        order_id = data.split(":", 1)[1]
        result = growth_features.reject_refund(q.from_user.id, order_id)
        if result.get("forbidden"):
            return
        try:
            await q.edit_message_text(result.get("message") or result.get("error") or "Готово")
        except Exception:
            pass
        return

    if data.startswith("rev_star:"):
        parts = data.split(":")
        order_id = parts[1] if len(parts) > 1 else ""
        rating = _parse_int(parts[2] if len(parts) > 2 else 0, 0) or 0
        result = growth_features.start_order_review(q.from_user.id, order_id, rating)
        if result.get("ok"):
            user_states[q.from_user.id] = "WAIT_REVIEW"
        else:
            try:
                await context.bot.send_message(q.from_user.id, f"❌ {i18n.localize_user_text(result.get('error') or i18n.tu(q.from_user.id, 'review_start_fail'), user_id=q.from_user.id)}")
            except Exception:
                pass
        return

    if data.startswith("rev_comment:"):
        order_id = data.split(":", 1)[1]
        result = growth_features.start_order_review(q.from_user.id, order_id, None)
        if result.get("ok"):
            user_states[q.from_user.id] = "WAIT_REVIEW"
        else:
            try:
                await context.bot.send_message(q.from_user.id, f"❌ {i18n.localize_user_text(result.get('error') or i18n.tu(q.from_user.id, 'review_start_fail'), user_id=q.from_user.id)}")
            except Exception:
                pass
        return

    if data.startswith("rev_dismiss:"):
        order_id = data.split(":", 1)[1]
        growth_features.dismiss_review_reminder(q.from_user.id, order_id)
        return

    if data == "leave_review":
        user_states[q.from_user.id] = "WAIT_REVIEW"
        await context.bot.send_message(q.from_user.id, i18n.tu(q.from_user.id, "write_review"))
        return

    if data.startswith("donate_amount_") or data == "donate_custom":
        if data == "donate_custom":
            user_states[q.from_user.id] = "WAIT_DONATE_CUSTOM"
            await q.edit_message_text("✍️ Введіть суму підтримки в гривнях (наприклад: 150):")
            return
        amount = int(data.split("_")[-1])
        stars_amount = max(1, round(amount * 0.5))
        btns = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"💳 Карткою (UAH)", callback_data=f"donate_card_{amount}")],
            [InlineKeyboardButton(f"⭐ Telegram Stars ({stars_amount}⭐)", callback_data=f"donate_stars_{amount}")],
            [InlineKeyboardButton("🔙 Назад", callback_data="donate_back")],
        ])
        await q.edit_message_text(
            f"💖 Підтримка на *{amount} грн*\n\nОбери спосіб оплати:",
            reply_markup=btns, parse_mode="Markdown"
        )
        return

    if data == "donate_back":
        btns = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"💳 {a} грн", callback_data=f"donate_amount_{a}") for a in DONATE_AMOUNTS[:3]],
             [InlineKeyboardButton(f"💳 {a} грн", callback_data=f"donate_amount_{a}") for a in DONATE_AMOUNTS[3:]],
             [InlineKeyboardButton("✍️ Своя сума", callback_data="donate_custom")]]
        )
        await q.edit_message_text(
            "💖 *Підтримати бота*\n\nОбери суму підтримки (гривнями або зірками Telegram):",
            reply_markup=btns, parse_mode="Markdown"
        )
        return

    if data.startswith("donate_card_"):
        amount = int(data.split("_")[-1])
        don_uid = q.from_user.id
        don_id = db_exec("INSERT INTO donations (user_id, username, amount, method, status, created_at) VALUES (?,?,?,?,?,?)",
                         (don_uid, q.from_user.username or "", amount, "card", "pending", created_at_now())).lastrowid
        btn = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Я переказав", callback_data=f"donate_confirmed_{don_id}")]])
        await q.edit_message_text(
            f"💳 *Переказ на карту*\n\n"
            f"Карта: `{PAYMENT_CARD}`\n"
            f"Сума: *{amount} грн*\n\n"
            f"Після переказу натисни кнопку нижче 👇",
            reply_markup=btn, parse_mode="Markdown"
        )
        return

    if data.startswith("donate_stars_"):
        amount = int(data.split("_")[-1])
        stars_amount = max(1, round(amount * 0.5))
        don_uid = q.from_user.id
        don_id = db_exec("INSERT INTO donations (user_id, username, amount, method, status, created_at) VALUES (?,?,?,?,?,?)",
                         (don_uid, q.from_user.username or "", amount, "stars", "pending", created_at_now())).lastrowid
        try:
            await context.bot.send_invoice(
                chat_id=don_uid,
                title="💖 Підтримка бота",
                description=f"Підтримка Nezuko UC Shop на {stars_amount}⭐",
                payload=f"donate_stars_{don_id}_{don_uid}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(f"Підтримка ({amount} грн)", stars_amount)],
            )
            await q.edit_message_text("⭐ Інвойс надіслано! Оплатіть зірками у повідомленні вище.")
        except Exception as e:
            await q.edit_message_text(f"❌ Помилка створення інвойсу: {e}")
        return

    if data.startswith("donate_confirmed_"):
        don_id = int(data.split("_")[-1])
        don = db_query_one("SELECT user_id, username, amount, method FROM donations WHERE id=?", (don_id,))
        if not don:
            await q.answer(i18n.tu(q.from_user.id, "donate_missing")); return
        try:
            don_owner_ok = int(don[0] or 0) == int(q.from_user.id or 0) and int(q.from_user.id or 0) != 0
        except (TypeError, ValueError):
            don_owner_ok = False
        if not don_owner_ok:
            logging.warning(f"[SECURITY] donate_confirmed_ ownership mismatch: caller={q.from_user.id} donation={don_id}")
            await q.answer("Це не ваш донат.", show_alert=True); return
        db_exec("UPDATE donations SET status='unverified' WHERE id=?", (don_id,))
        btns = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Підтвердити", callback_data=f"donate_ok_{don_id}"),
            InlineKeyboardButton("❌ Відхилити", callback_data=f"donate_no_{don_id}")
        ]])
        try:
            await context.bot.send_message(MY_ID,
                f"💖 ДОНАТ!\n👤 {user_label(don[1], don[0])}\n💵 {don[2]} грн\n💳 {don[3]}\n🆔 #{don_id}",
                reply_markup=btns)
        except: pass
        await q.edit_message_text("🙏 Дякуємо! Адмін перевірить переказ і підтвердить незабаром.")
        return

    if data.startswith("donate_ok_"):
        if not is_admin(q.from_user.id): return
        don_id = int(data.split("_")[-1])
        don = db_query_one("SELECT user_id, username, amount FROM donations WHERE id=?", (don_id,))
        if don:
            db_exec("UPDATE donations SET status='done' WHERE id=?", (don_id,))
            log_admin_action(q.from_user.id, "DONATE_OK", f"don_id={don_id} amount={don[2]} user={don[0]}")
            _send_tg_message(don[0], f"💖 Дякуємо за підтримку на {don[2]} грн! Ти справжній герой 🌸")
        await q.edit_message_text(f"✅ Донат #{don_id} підтверджено.")
        return

    if data.startswith("donate_no_"):
        if not is_admin(q.from_user.id): return
        don_id = int(data.split("_")[-1])
        don = db_query_one("SELECT user_id, amount FROM donations WHERE id=?", (don_id,))
        if don:
            db_exec("UPDATE donations SET status='canceled' WHERE id=?", (don_id,))
            _send_tg_message(don[0], f"❌ Ваш донат ({don[1]} грн) не підтверджено. Зверніться в підтримку.")
        await q.edit_message_text(f"❌ Донат #{don_id} відхилено.")
        return

    if data.startswith("delrev_"):
        if is_admin(q.from_user.id):
            review_id = _parse_int(data[7:], 0) or 0
            if review_id:
                id_col = _reviews_id_column()
                db_exec(f"DELETE FROM reviews WHERE {id_col}=?", (review_id,))
            await q.edit_message_text("🗑 Відгук видалено.")
        return

    if data.startswith("stars_buy_"):
        await q.answer("Купівля балів за зірки вимкнена", show_alert=True)
        return
        pkg_id = data[len("stars_buy_"):]
        pkg = next((p for p in STARS_PACKAGES if p["id"] == pkg_id), None)
        if not pkg:
            await q.answer("❌ Пакет не знайдено", show_alert=True); return
        try:
            await context.bot.send_invoice(
                chat_id=q.from_user.id,
                title=f"⭐ {pkg['points']} балів",
                description=pkg["label"],
                payload=f"stars_points_{pkg_id}_{q.from_user.id}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(pkg["label"], pkg["stars"])],
            )
        except Exception as e:
            logging.warning(f"stars_buy send_invoice error: {e}")
            await context.bot.send_message(
                q.from_user.id,
                f"❌ Не вдалося створити інвойс: {e}\n\nПереконайтесь, що у бота увімкнені платежі Telegram Stars у @BotFather → Payments."
            )
        return

    if data.startswith("ok_"):
        if not is_admin(q.from_user.id): return
        _admin_touch(q.from_user.id)
        order_id = data[3:]
        res = db_query_one("SELECT chat_id, pack, status FROM orders WHERE id=?", (order_id,))
        if not res:
            await _edit_cb_message(q, "❌ Замовлення не знайдено."); return
        chat_id, pack, order_status = res
        if str(order_status or "") == "done":
            await _edit_cb_message(q, f"✅ Замовлення {order_id} вже виконано."); return
        if str(order_status or "") != "pending":
            await _edit_cb_message(q, "⚠️ Замовлення вже оброблено."); return
        cur = db_exec(
            "UPDATE orders SET status='done', completed_at=? WHERE id=? AND status=?",
            (created_at_now(), order_id, "pending"),
        )
        if _exec_rowcount(cur) != 1:
            await _edit_cb_message(q, "⚠️ Замовлення вже оброблено."); return
        log_admin_action(q.from_user.id, "ORDER_DONE", f"order={order_id} pack={pack} user={chat_id}")
        amount_row = db_query_one("SELECT amount FROM orders WHERE id=?", (order_id,))
        growth_features.process_completed_order_rewards(order_id, chat_id, amount_row[0] if amount_row else 0)
        shop_plus.on_order_completed(order_id, chat_id, amount_row[0] if amount_row else 0, pack, send_share=False)
        try:
            gift_certificates.on_payment_confirmed(order_id)
        except Exception as gift_exc:
            logging.warning("gift cert issue after callback confirm failed: %s", gift_exc)
        if "Мікс UC" in pack:
            done_msg = i18n.tu(chat_id, "order_done_mix", pack=dynamic_label(pack))
        else:
            done_msg = i18n.tu(chat_id, "order_done", pack=dynamic_label(pack))
        share = shop_plus.share_markup(chat_id)
        share_btn = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tu(chat_id, "share_clan"), url=share["inline_keyboard"][0][0]["url"])]])
        try: await context.bot.send_message(chat_id, done_msg, reply_markup=share_btn)
        except: pass
        check_achievements(chat_id)
        invalidate_user_read_cache(chat_id)
        await _edit_cb_message(
            q,
            f"✅ Замовлення {order_id} виконано.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📢 В канал", callback_data=f"chpost_order:{order_id}")]]),
        )
        return

    if data.startswith("no_"):
        if not is_admin(q.from_user.id): return
        _admin_touch(q.from_user.id)
        order_id = data[3:]
        res = db_query_one("SELECT chat_id, pack FROM orders WHERE id=?", (order_id,))
        if not res:
            await _edit_cb_message(q, "❌ Замовлення не знайдено."); return
        chat_id, pack = res
        if not cancel_order_and_refund(order_id):
            await _edit_cb_message(q, "⚠️ Замовлення вже оброблено."); return
        log_admin_action(q.from_user.id, "ORDER_CANCELED", f"order={order_id} pack={pack} user={chat_id}")
        try: await context.bot.send_message(chat_id, i18n.tu(chat_id, "order_canceled", pack=pack))
        except: pass
        invalidate_user_read_cache(chat_id)
        await _edit_cb_message(q, f"❌ Замовлення {order_id} відхилено.")
        return

    if data.startswith("wspin_"):
        if not is_admin(q.from_user.id): return
        spin_id = int(data[6:])
        spin = db_query_one("SELECT user_id, username, status FROM pending_wheel_spins WHERE id=?", (spin_id,))
        if not spin:
            await q.edit_message_text("❌ Запит не знайдено."); return
        if spin[2] != "pending":
            await q.edit_message_text("⚠️ Цей запит вже оброблено."); return
        prize = spin_wheel_random(PAID_WHEEL_PRIZES)
        cur = db_exec(
            "UPDATE pending_wheel_spins SET status='done', prize_id=? WHERE id=? AND status='pending'",
            (prize["id"], spin_id),
        )
        if _exec_rowcount(cur) != 1:
            await q.edit_message_text("⚠️ Цей запит вже оброблено."); return
        db_exec("INSERT OR IGNORE INTO wheel_data (user_id) VALUES (?)", (spin[0],))
        db_exec("UPDATE wheel_data SET paid_spin_count=paid_spin_count+1 WHERE user_id=?", (spin[0],))
        deliver_wheel_prize(spin[0], spin[1], prize)
        check_achievements(spin[0])
        invalidate_user_read_cache(spin[0])
        await q.edit_message_text(f"✅ Колесо #/{spin_id} крутнуто!\n🎁 Приз: {prize['name']}\n👤 {'@'+spin[1] if spin[1] else str(spin[0])}")
        return

    if data.startswith("wdeny_"):
        if not is_admin(q.from_user.id): return
        spin_id = int(data[6:])
        spin = db_query_one("SELECT user_id, username, status FROM pending_wheel_spins WHERE id=?", (spin_id,))
        if not spin:
            await q.edit_message_text("❌ Запит не знайдено."); return
        if spin[2] != "pending":
            await q.edit_message_text("⚠️ Цей запит вже оброблено."); return
        cur = db_exec(
            "UPDATE pending_wheel_spins SET status='denied' WHERE id=? AND status='pending'",
            (spin_id,),
        )
        if _exec_rowcount(cur) != 1:
            await q.edit_message_text("⚠️ Цей запит вже оброблено."); return
        try: await context.bot.send_message(spin[0], i18n.tu(spin[0], "paid_wheel_rejected"))
        except: pass
        await q.edit_message_text(f"❌ Запит #{spin_id} відхилено.\n👤 {'@'+spin[1] if spin[1] else str(spin[0])}")
        return

    if data.startswith("paid_"):
        order_id = data[5:]
        pay_uid = q.from_user.id
        res = db_query_one("SELECT pack, player_id, amount, status, chat_id, payment_card_id, payment_bank, payment_method, payment, created_at FROM orders WHERE id=?", (order_id,))
        if not res:
            await q.answer(i18n.tu(q.from_user.id, "order_missing")); return
        pack, player_id, amount_str, status, chat_id = res[:5]
        paid_card_id = res[5] if len(res) > 5 else None
        paid_bank = res[6] if len(res) > 6 else None
        paid_method = res[7] if len(res) > 7 else None
        paid_kind = res[8] if len(res) > 8 else None
        if not _order_belongs_to(chat_id, pay_uid):
            logging.warning(f"[SECURITY] paid_ callback ownership mismatch: caller={pay_uid} order={order_id}")
            await q.answer(i18n.tu(q.from_user.id, "order_missing")); return
        if status != "pending":
            await q.answer(i18n.tu(q.from_user.id, "order_already")); return
    
        if _check_suspicious_player_id(player_id, pay_uid):
            try:
                await context.bot.send_message(MY_ID, f"🕵️ Підозрілий PUBG ID!\n🎮 ID: {player_id}\n👤 {user_label(q.from_user.username, pay_uid)}\nЦей ID вже використовувався з інших акаунтів!")
            except: pass

        notif_row = db_query_one("SELECT notified_admin FROM orders WHERE id=?", (order_id,))
        if not (notif_row and notif_row[0]):
            try:
                btns = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data=f"ok_{order_id}"), InlineKeyboardButton("❌ Відхилити", callback_data=f"no_{order_id}")]])
                rise_marker = "⭐️ НАБІР ПІДЙОМ\n" if "Набір Підйом" in pack else ""
                await context.bot.send_message(MY_ID, f"💰 ОПЛАТА (Telegram)!\n{rise_marker}🆔 {order_id}\n👤 {user_label(q.from_user.username, pay_uid)}\n🎁 {pack}\n🎮 ID: {player_id}\n💵 {amount_str} грн", reply_markup=btns)
                db_exec("UPDATE orders SET notified_admin=1 WHERE id=?", (order_id,))
            except: pass

        try:
            amount_uah = float(amount_str) if amount_str else 0
        except (ValueError, TypeError):
            amount_uah = 0

        # M1/H1: only Monobank-payable orders with a positive amount may be auto-checked.
        paid_parsed_amount = _parse_order_amount_uah(amount_str)
        if _order_blocks_monobank_auto(paid_card_id, paid_bank, paid_method, paid_kind):
            await q.edit_message_text(
                "ℹ️ Це замовлення не оплачується через Monobank.\n"
                "Оплату перевірить адмін — авто-перевірка для нього не виконується."
            )
            return
        if paid_parsed_amount is None or paid_parsed_amount <= 0 or amount_uah <= 0:
            await q.edit_message_text(
                "ℹ️ Це замовлення без оплати (бонус).\n"
                "Його перевірить адмін — авто-перевірка оплати не виконується."
            )
            return

        # H2: another user has an active pending Monobank order for the same amount.
        paid_competitors = _monobank_amount_competitors(order_id, paid_parsed_amount, chat_id)
        if paid_competitors:
            logging.warning(f"[SECURITY] paid_ ambiguous amount for order={order_id}: competitors={[c[0] for c in paid_competitors]}")
            _notify_admin_monobank_ambiguous(paid_parsed_amount, [order_id] + [c[0] for c in paid_competitors], "Telegram", checked_order_id=order_id)
            await q.edit_message_text(
                "🕵️ Замовлення передано адміну на ручну перевірку оплати.\n"
                "Зачекайте, будь ласка — ми повідомимо вас."
            )
            return

        await q.edit_message_text(
            f"⏳ <b>Перевіряємо оплату...</b>\n\n"
            f"🆔 Замовлення {order_id}\n"
            f"📦 {pack}\n"
            f"💵 {amount_str} грн\n\n"
            f"Перевіряємо надходження коштів через Monobank API...",
            parse_mode="HTML"
        )

        result = await asyncio.to_thread(
            _ps_verify_and_deliver,
            order_id=order_id,
            pack=pack,
            player_id=player_id,
            amount_uah=amount_uah,
            chat_id=chat_id,
            bot_token=TOKEN,
        )

        verified = result.get("verified", False)
        msg = result.get("message", "")
        fc_order_id = result.get("fazercards_order_id")
        fc_status = result.get("fazercards_status")
        mono_tx_id = result.get("monobank_tx_id")

        if verified:
            _fake_pay_reset(pay_uid)
            db_exec(
                "UPDATE orders SET payment_verified=1, monobank_tx_id=?, fazercards_order_id=?, fazercards_status=? WHERE id=?",
                (mono_tx_id or "", fc_order_id or "", fc_status or "", order_id)
            )

            fragment_delivery.maybe_schedule_for_paid_order(order_id)
            try:
                gift_certificates.on_payment_confirmed(order_id)
            except Exception as gift_exc:
                logging.warning("gift cert issue after bot verify failed: %s", gift_exc)
            if fc_order_id:
                db_exec("UPDATE orders SET auto_delivered=1, status='processing' WHERE id=?", (order_id,))
                btn = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 В меню", callback_data="back_to_main")]])
                await q.edit_message_text(msg, reply_markup=btn, parse_mode="HTML")
                try:
                    await context.bot.send_message(MY_ID,
                        f"🤖 <b>АВТО-ВИДАЧА UC</b>\n"
                        f"🆔 {order_id}\n"
                        f"📦 {pack}\n"
                        f"🎮 ID: {player_id}\n"
                        f"💵 {amount_str} грн\n"
                        f"✅ Monobank: {mono_tx_id}\n"
                        f"📦 FazerCards: {fc_order_id} ({fc_status})",
                        parse_mode="HTML"
                    )
                except: pass
            else:
                btn = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 В меню", callback_data="back_to_main")]])
                await q.edit_message_text(msg, reply_markup=btn, parse_mode="HTML")
                try:
                    await context.bot.send_message(MY_ID,
                        f"✅ <b>Оплата підтверджена (Monobank)</b>\n"
                        f"🆔 {order_id}\n"
                        f"📦 {pack} (ручна видача)\n"
                        f"🎮 ID: {player_id}\n"
                        f"💵 {amount_str} грн\n"
                        f"💳 Monobank tx: {mono_tx_id}",
                        parse_mode="HTML"
                    )
                except: pass

            check_achievements(chat_id)
        else:
            _fake_pay_inc(pay_uid)
            if _check_fake_pay(pay_uid):
                db_exec("INSERT OR IGNORE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
                        (pay_uid, "Авто-бан: 5 невдалих спроб оплати за годину", created_at_now()))
                logging.warning(f"[SECURITY] Auto-banned for 5 failed payments: uid={pay_uid}")
                try:
                    await context.bot.send_message(MY_ID, f"🚫 Авто-бан: 5 невдалих оплат\n👤 {user_label(q.from_user.username, pay_uid)}")
                except: pass
                await q.answer(i18n.tu(pay_uid, "pay_banned")); return
            btn = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tu(pay_uid, "i_paid"), callback_data=f"paid_{order_id}")]])
            await q.edit_message_text(msg, reply_markup=btn, parse_mode="HTML")
        return
    if data == "promo_create":
        if is_admin(q.from_user.id):
            user_states[q.from_user.id] = {"step": "WAIT_PROMO_CODE_NAME"}
            await context.bot.send_message(q.from_user.id, "🎁 Введіть назву промокоду:")
        return

    if data.startswith("tkt_cat_"):
        category = data[8:]
        user_states[q.from_user.id] = {"step": "TICKET_MSG", "category": category}
        await context.bot.send_message(
            q.from_user.id,
            i18n.tu(q.from_user.id, "ticket_chosen", category=category),
            parse_mode="Markdown"
        )
        return

    if data.startswith("tkt_reply_"):
        if not is_admin(q.from_user.id): return
        ticket_id = int(data[10:])
        ticket = db_query_one("SELECT user_id, username, category, message FROM tickets WHERE id=?", (ticket_id,))
        if not ticket:
            await q.answer("Тікет не знайдено."); return
        user_label_str = f"@{ticket[1]}" if ticket[1] else str(ticket[0])
        user_states[q.from_user.id] = {"step": "TICKET_REPLY", "ticket_id": ticket_id, "ticket_user_id": ticket[0]}
        await context.bot.send_message(
            q.from_user.id,
            f"✏️ Відповідь на тікет *#{ticket_id}*\n📂 {ticket[2]}\n👤 {user_label_str}\n\n💬 _{ticket[3]}_\n\nВведіть вашу відповідь:",
            parse_mode="Markdown"
        )
        return

    if data.startswith("promo_del_"):
        if is_admin(q.from_user.id):
            code = data[10:]
            db_exec("DELETE FROM promo_codes WHERE code=?", (code,))
            db_exec("DELETE FROM used_promo_codes WHERE code=?", (code,))
            await q.edit_message_text(f"🗑 Промокод {code} видалено.")
        return

    if data.startswith("promo_bonus_"):
        uid = q.from_user.id
        if not is_admin(uid): return
        bonus_type = data[12:]
        state = user_states.get(uid)
        if not isinstance(state, dict) or state.get("step") != "WAIT_PROMO_BONUS": return
        state["bonus_type"] = bonus_type
        state["step"] = "WAIT_PROMO_USES"
        bonus_name = BONUS_TYPES.get(bonus_type, bonus_type)
        await context.bot.send_message(uid, f"✅ Бонус: {bonus_name}\nВведіть кількість активацій (-1 = безліміт):")
        return


async def _send_db_to_owner(context: ContextTypes.DEFAULT_TYPE):
    if USE_POSTGRES:
        return
    try:
        tmp = DB_PATH + ".send_tmp"
        with db_lock:
            src = sqlite3.connect(DB_PATH)
            dst = sqlite3.connect(tmp)
            src.backup(dst)
            dst.close()
            src.close()
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        with open(tmp, "rb") as f:
            await context.bot.send_document(
                chat_id=MY_ID,
                document=f,
                filename=f"bot_{now}.db",
                caption=f"🗄 Автобекап БД • {now}"
            )
        try: os.remove(tmp)
        except: pass
    except Exception as e:
        logging.warning(f"send_db_to_owner error: {e}")


def _gift_cert_stars_payload(payload):
    text = str(payload or "")
    if not text.startswith("gift_cert_"):
        return None
    parts = text.split("_")
    # gift_cert_{order_id}_{user_id}
    if len(parts) < 4:
        return None
    order_id = parts[2]
    try:
        uid = int(parts[3])
    except (TypeError, ValueError):
        return None
    return order_id, uid


async def pre_checkout_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    if str(getattr(query, "invoice_payload", "") or "").startswith("stars_points_"):
        await query.answer(ok=False, error_message="Купівля балів за зірки вимкнена")
        return
    parsed = _gift_cert_stars_payload(getattr(query, "invoice_payload", "") or "")
    if parsed:
        order_id, uid = parsed
        row = db_query_one("SELECT chat_id, pack, amount, status, payment_method FROM orders WHERE id=?", (order_id,))
        ok = bool(row) and int(row[0] or 0) == int(query.from_user.id) == uid and gift_certificates.is_gift_cert_pack(row[1]) and str(row[3] or "") == "pending"
        if ok:
            stored = db_query_one("SELECT crypto_amount FROM orders WHERE id=?", (order_id,))
            try:
                expected = int(float((stored[0] if stored else 0) or 0))
            except (TypeError, ValueError):
                expected = 0
            if expected <= 0:
                expected = gift_certificates.stars_for_uah(gift_certificates.amount_from_pack(row[1]), get_effective_stars_rate())
            try:
                paid = int(query.total_amount)
            except (TypeError, ValueError):
                paid = -1
            currency = str(getattr(query, "currency", "") or "").upper()
            ok = paid == int(expected) and (not currency or currency == "XTR")
        if not ok:
            await query.answer(ok=False, error_message="Невірне замовлення сертифіката")
            return
    await query.answer(ok=True)

async def successful_payment_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    payload = payment.invoice_payload
    uid = update.effective_user.id
    parsed_gift = _gift_cert_stars_payload(payload)
    if parsed_gift:
        order_id, payload_uid = parsed_gift
        try:
            paid_amount = int(payment.total_amount)
        except (TypeError, ValueError):
            paid_amount = -1
        currency = str(getattr(payment, "currency", "") or "").upper()
        row = db_query_one("SELECT chat_id, pack, amount, status, crypto_amount FROM orders WHERE id=?", (order_id,))
        if not row or int(row[0] or 0) != int(uid) or int(payload_uid) != int(uid) or not gift_certificates.is_gift_cert_pack(row[1]):
            logging.warning("[SECURITY] gift cert Stars payload mismatch uid=%s order=%s", uid, order_id)
            return
        if str(row[3] or "") not in ("pending", "done"):
            logging.warning("[SECURITY] gift cert Stars payment for non-payable order=%s status=%s", order_id, row[3])
            return
        try:
            expected = int(float(row[4] or 0))
        except (TypeError, ValueError):
            expected = 0
        if expected <= 0:
            expected = gift_certificates.stars_for_uah(gift_certificates.amount_from_pack(row[1]), get_effective_stars_rate())
        if paid_amount != int(expected) or (currency and currency != "XTR"):
            logging.warning("[SECURITY] gift cert Stars amount mismatch order=%s paid=%s expected=%s", order_id, paid_amount, expected)
            return
        charge_id = str(getattr(payment, "telegram_payment_charge_id", "") or "").strip()
        if charge_id:
            cur = db_exec(
                "INSERT OR IGNORE INTO telegram_star_charges (charge_id, user_id, payload, amount, created_at) VALUES (?,?,?,?,?)",
                (charge_id, str(uid), str(payload or ""), paid_amount, created_at_now()),
            )
            if _exec_rowcount(cur) == 0:
                logging.warning("[SECURITY] Duplicate gift cert Stars payment ignored: charge already processed (uid=%s)", uid)
                gift_certificates.on_payment_confirmed(order_id)
                return
        db_exec("UPDATE orders SET payment_verified=1, payment_method=? WHERE id=?", ("stars", order_id))
        issued = gift_certificates.on_payment_confirmed(order_id)
        code = (issued or {}).get("code") or ""
        if code:
            await update.message.reply_text(
                i18n.tu(uid, "gift_issued", code=code, amount=gift_certificates.amount_from_pack(row[1])),
                parse_mode="HTML",
            )
        else:
            await update.message.reply_text(i18n.tu(uid, "gift_paid_pending"))
        return
    try:
        parts = payload.split("_")
        pkg_id = "_".join(parts[2:4])
        pkg = next((p for p in STARS_PACKAGES if p["id"] == pkg_id), None)
        if not pkg:
            logging.warning(f"Unknown stars package in payload: {payload}")
            return
        try:
            paid_amount = int(payment.total_amount)
        except (TypeError, ValueError):
            paid_amount = -1
        currency = str(getattr(payment, "currency", "") or "").upper()
        if paid_amount != int(pkg["stars"]) or (currency and currency != "XTR"):
            logging.warning(
                f"[SECURITY] Stars payment amount mismatch: payload={payload} paid={paid_amount} {currency} expected={pkg['stars']} XTR"
            )
            try:
                _send_tg_message(MY_ID, f"⚠️ Оплата зірками не збігається з пакетом\n👤 ID: {uid}\n💫 Сплачено: {paid_amount} {currency}\n📦 Пакет: {pkg['label']}")
            except Exception:
                pass
            return
        charge_id = str(getattr(payment, "telegram_payment_charge_id", "") or "").strip()
        if charge_id:
            cur = db_exec(
                "INSERT OR IGNORE INTO telegram_star_charges (charge_id, user_id, payload, amount, created_at) VALUES (?,?,?,?,?)",
                (charge_id, str(uid), str(payload or ""), paid_amount, created_at_now()),
            )
            if _exec_rowcount(cur) == 0:
                logging.warning(f"[SECURITY] Duplicate Stars payment ignored: charge already processed (uid={uid})")
                return
        points = pkg["points"]
        db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,0)", (uid,))
        db_exec("UPDATE user_points SET points=points+? WHERE user_id=?", (points, uid))
        db_exec("INSERT INTO user_points_tx (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
                (uid, points, f"Купівля за зірки: {pkg['label']}", created_at_now()))
        uname = update.effective_user.username or str(uid)
        logging.info(f"Stars payment: {uname} bought {points} points ({pkg['stars']}⭐)")
        _send_tg_message(MY_ID, f"⭐ Оплата зірками!\n👤 @{uname} (ID: {uid})\n🪙 +{points} балів\n💫 {pkg['stars']} Stars")
        await update.message.reply_text(
            i18n.tu(uid, "stars_paid", points=points),
            parse_mode="Markdown"
        )
    except Exception as e:
        logging.error(f"successful_payment_handler error: {e}")
        await update.message.reply_text(i18n.tu(uid, "stars_paid_fallback"))


# --- MAIN ---
def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("shop", shop_command))
    app.add_handler(CommandHandler("buy", buy_command))
    app.add_handler(CommandHandler("support", support_command))
    app.add_handler(CommandHandler("ticket", support_command))
    app.add_handler(CommandHandler("policy", policy_command))
    app.add_handler(CommandHandler("reviews", reviews_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("faq", faq_command))
    app.add_handler(CommandHandler("gift", gift_command))
    app.add_handler(CommandHandler("redeem", redeem_command))
    app.add_handler(CommandHandler("mypromos", mypromos_command))
    app.add_handler(CommandHandler("calc", calc_command))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("orders", orders_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("find", find_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("msg", msg_command))
    app.add_handler(CommandHandler("achievements", achievements_command))
    app.add_handler(CommandHandler("profile", profile_command))
    app.add_handler(CommandHandler("language", language_command))
    app.add_handler(CommandHandler("lang", language_command))
    app.add_handler(CommandHandler("setprice", setprice_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("importdb", importdb_command))
    app.add_handler(CommandHandler("ban", ban_command))
    app.add_handler(CommandHandler("unban", unban_command))
    app.add_handler(CommandHandler("restartbot", restartbot_command))
    app.add_handler(CommandHandler("migrate_to_postgres", migrate_to_postgres_command))
    app.add_handler(PreCheckoutQueryHandler(pre_checkout_handler))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.VIDEO | filters.Document.ALL |
         filters.Sticker.ALL | filters.VOICE | filters.ANIMATION) & ~filters.COMMAND,
        handle_broadcast_media
    ))
    app.add_handler(CallbackQueryHandler(callback))
    if app.job_queue:
        app.job_queue.run_repeating(_send_db_to_owner, interval=3600, first=3600)
        app.job_queue.run_repeating(growth_features.job_queue_tick, interval=300, first=60)
        app.job_queue.run_repeating(shop_plus.job_queue_tick, interval=300, first=90)
        app.job_queue.run_repeating(owner_alerts.job_queue_tick, interval=60, first=30)
    else:
        owner_alerts.start_fallback_worker()
    logging.info("Бот запущено!")
    app.run_polling(drop_pending_updates=True)

def _notify_gift_cert_buyer(user_id, cert):
    cert = cert or {}
    code = cert.get("code") or ""
    amount = cert.get("amount_uah") or ""
    if not code:
        return
    _send_tg_message(user_id, i18n.tu(user_id, "gift_issued", code=code, amount=amount), parse_mode="HTML")


def _configure_growth_features():
    gift_certificates.configure(
        db_exec=db_exec,
        db_query=db_query,
        db_query_one=db_query_one,
        db_in_transaction=db_in_transaction,
        created_at_now=created_at_now,
        id_type=_migration_id_type(),
        notify_buyer=_notify_gift_cert_buyer,
        invalidate_user_read_cache=invalidate_user_read_cache,
    )
    gift_certificates.ensure_schema()
    customer_features.configure(
        db_query=db_query,
        db_query_one=db_query_one,
        get_setting=get_setting,
        set_setting=set_setting,
        kyiv_now=_kyiv_now,
        manager_dm_url=growth_features.manager_dm_url,
    )
    growth_features.configure(
        db_query=db_query,
        db_query_one=db_query_one,
        db_exec=db_exec,
        get_setting=get_setting,
        set_setting=set_setting,
        created_at_now=created_at_now,
        owner_id=MY_ID,
        get_miniapp_url=get_miniapp_url,
        is_banned=is_banned,
        add_points=add_points,
        get_points=get_points,
        send_tg_message=_send_tg_message,
        bot_token=TOKEN,
        get_table_columns=get_table_columns,
        conn=conn,
        all_packs=ALL_PACKS,
        gift_packs=GIFT_PACKS,
        pubg_packs=PUBG_PACKS,
        get_effective_price=get_effective_price,
        get_all_effective_prices=get_all_effective_prices,
        purge_discontinued_cart_gifts=purge_discontinued_tg_gifts_from_cart,
        invalidate_prices_cache=invalidate_prices_cache,
        is_admin=is_admin,
        trigger_price_drop_check_async=trigger_price_drop_check_async,
        on_order_completed=lambda order_id, user_id, amount, pack=None: shop_plus.on_order_completed(order_id, user_id, amount, pack, send_share=True),
        vip_referral_extra_pct=lambda uid: (shop_plus.get_user_vip(uid) or {}).get("referral_extra_pct") or 0,
    )
    growth_features.ensure_schema()
    shop_plus.configure(
        db_query=db_query,
        db_query_one=db_query_one,
        db_exec=db_exec,
        get_setting=get_setting,
        set_setting=set_setting,
        created_at_now=created_at_now,
        owner_id=MY_ID,
        get_miniapp_url=get_miniapp_url,
        add_points=add_points,
        send_tg_message=_send_tg_message,
        bot_token=TOKEN,
        get_table_columns=get_table_columns,
        conn=conn,
        gift_packs=GIFT_PACKS,
        pubg_packs=PUBG_PACKS,
        get_effective_price=get_effective_price,
        invalidate_prices_cache=invalidate_prices_cache,
        invalidate_read_caches=invalidate_all_read_caches,
        is_banned=is_banned,
        shop_tag=SHOP_TAG,
        growth_settings=growth_features.growth_public_settings,
        notify_price_drops_now=notify_price_drops_now,
        notify_happy_hour_subscribers=growth_features.notify_happy_hour_price_subscribers,
    )
    shop_plus.ensure_schema()
    i18n.configure(
        db_query_one=db_query_one,
        db_exec=db_exec,
        created_at_now=created_at_now,
        invalidate_user_read_cache=invalidate_user_read_cache,
    )
    i18n.ensure_schema()
    purge_discontinued_tg_gifts_from_cart()
    try:
        upgrade_telegram_id_columns_to_bigint(conn)
    except Exception as exc:
        logging.warning("telegram id BIGINT migration failed: %s", exc)
        try:
            conn.rollback()
        except Exception:
            pass


_configure_growth_features()

if __name__ == "__main__":
    import time as _time
    import asyncio as _asyncio
    start_policy_server()
    start_db_backup()
    start_payment_webhooks()
    start_fazercards_poller()
    start_crypto_poller()
    if os.environ.get("DISABLE_BOT") == "1":
        logging.info("DISABLE_BOT=1 — бот вимкнено. Веб-сервер працює на порту 5000.")
        while True:
            _time.sleep(3600)
    _conflict_count = 0
    while True:
        try:
            _conflict_count = 0
            main()
        except Exception as _e:
            _err_str = str(_e).lower()
            if "conflict" in _err_str or "terminated by other" in _err_str:
                _conflict_count += 1
                _wait = min(30 * _conflict_count, 120)
                logging.warning(
                    f"⚠️ Конфлікт: інший екземпляр бота вже запущений! "
                    f"Очікування {_wait} сек перед перезапуском (спроба {_conflict_count})..."
                )
                _time.sleep(_wait)
            else:
                logging.warning(f"Бот зупинився ({_e}), перезапуск через 15 сек...")
                _time.sleep(15)
        finally:
            try:
                loop = _asyncio.get_event_loop()
                if loop.is_closed():
                    _asyncio.set_event_loop(_asyncio.new_event_loop())
            except Exception:
                _asyncio.set_event_loop(_asyncio.new_event_loop())
