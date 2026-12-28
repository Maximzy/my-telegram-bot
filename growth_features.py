"""Zero-cost growth and pricing helpers.

This module is intentionally independent of payment_service.py, Monobank
payment verification, and FazerCards. Currency rates use the public
read-only Monobank endpoint https://api.monobank.ua/bank/currency.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

MONOBANK_CURRENCY_URL = "https://api.monobank.ua/bank/currency"
USD_ISO = 840
UAH_ISO = 980
RATE_CACHE_SECONDS = 3600
DEFAULT_ORDER_DELAY_NOTICE = (
    "⏳ Твоє замовлення #{order_id} вже прийнято! Адмін зараз трохи зайнятий або може спати, "
    "тому видача займе трохи більше часу. Не хвилюйся — усе обов'язково виконаємо найближчим часом 🌸"
)
WAITING_ADMIN_STATUSES = ("pending",)

PUSH_PRESETS = [
    {
        "id": "royal_pass",
        "title": "Новий Royal Pass",
        "message": (
            "👑 Новий Royal Pass уже в PUBG Mobile!\n\n"
            "Встигни забрати сезонні нагороди — UC можна швидко купити в магазині Nezuko.\n"
            "Натисни кнопку нижче й обери потрібний пак 🌸"
        ),
    },
    {
        "id": "pubg_event",
        "title": "Новий івент / скіни PUBG",
        "message": (
            "🎮 Новий івент і свіжі скіни в PUBG Mobile!\n\n"
            "Поповни UC за пару хвилин і встигни на обмежені нагороди.\n"
            "Магазин Nezuko уже відкритий 🌸"
        ),
    },
    {
        "id": "uc_sale",
        "title": "Акція / бонуси на UC",
        "message": (
            "🔥 Акція на UC!\n\n"
            "Зараз вигідний момент поповнити рахунок — бонуси та швидка видача в магазині Nezuko.\n"
            "Відкрий Mini App і обери пак 🌸"
        ),
    },
    {
        "id": "tg_stars",
        "title": "Telegram Stars / Premium",
        "message": (
            "⭐ Telegram Stars і Premium уже в магазині Nezuko!\n\n"
            "Поповнюй зірки або оформлюй Premium швидко й зручно в Mini App.\n"
            "Натисни кнопку нижче 🌸"
        ),
    },
    {
        "id": "custom",
        "title": "Свій текст",
        "message": "",
    },
]

AUDIENCE_SOURCES = (
    ("user_profile", "user_id"),
    ("orders", "chat_id"),
    ("tickets", "user_id"),
    ("tickets", "chat_id"),
    ("pending_wheel_spins", "user_id"),
    ("referrals", "referrer_id"),
    ("referrals", "referred_id"),
    ("user_bonuses", "user_id"),
    ("user_achievements", "user_id"),
    ("user_points", "user_id"),
    ("cart", "user_id"),
    ("donations", "user_id"),
    ("notifications", "user_id"),
    ("wheel_data", "user_id"),
)

_ctx = {}
_rate_lock = threading.Lock()
_rate_mem = {"rate": None, "fetched_at": 0.0, "source": ""}
_broadcast_lock = threading.Lock()
_broadcast_state = {
    "running": False,
    "id": None,
    "total": 0,
    "sent": 0,
    "blocked": 0,
    "failed": 0,
    "status": "idle",
}
_jobs_started = False
_jobs_lock = threading.Lock()
_admin_msg_awaiting = {}
_referral_lock = threading.Lock()


def configure(**kwargs):
    _ctx.update(kwargs)


def _db_query(sql, params=()):
    return _ctx["db_query"](sql, params)


def _db_query_one(sql, params=()):
    return _ctx["db_query_one"](sql, params)


def _db_exec(sql, params=()):
    return _ctx["db_exec"](sql, params)


def _get_setting(key, default=""):
    return _ctx["get_setting"](key, default)


def _set_setting(key, value):
    return _ctx["set_setting"](key, str(value))


def _now():
    fn = _ctx.get("created_at_now")
    if fn:
        return fn()
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _owner_id():
    return int(_ctx.get("owner_id") or 0)


def _miniapp_url():
    fn = _ctx.get("get_miniapp_url")
    return (fn() if fn else "") or ""


def _is_banned(uid):
    fn = _ctx.get("is_banned")
    if fn:
        return bool(fn(uid))
    row = _db_query_one("SELECT user_id FROM banned_users WHERE user_id=?", (uid,))
    return bool(row)


def _add_points(uid, delta, reason=""):
    fn = _ctx.get("add_points")
    if fn:
        fn(uid, delta, reason)


def _send_plain(chat_id, text):
    try:
        import i18n as _i18n
        text = _i18n.localize_text(text, _i18n.get_user_lang(chat_id))
    except Exception:
        pass
    sender = _ctx.get("telegram_sender")
    if sender:
        sender(chat_id, text, None)
        return
    fn = _ctx.get("send_tg_message")
    if fn:
        fn(chat_id, text)


def _parse_float(value, default=None):
    try:
        if value is None or value == "":
            return default
        parsed = float(value)
        if parsed != parsed or parsed in (float("inf"), float("-inf")):
            return default
        return parsed
    except (TypeError, ValueError):
        return default


def _parse_int(value, default=None):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _setting_float(key, default):
    parsed = _parse_float(_get_setting(key, str(default)), default)
    return default if parsed is None else parsed


def _table_columns(table):
    getter = _ctx.get("get_table_columns")
    conn = _ctx.get("conn")
    if getter and conn is not None:
        try:
            return [str(c).lower() for c in getter(conn, table)]
        except Exception:
            return []
    return []


def _ensure_column(table, column, decl):
    cols = _table_columns(table)
    if cols and column.lower() not in cols:
        try:
            _db_exec(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except Exception as exc:
            logging.warning(f"growth schema: could not add {table}.{column}: {exc}")


def _growth_id_type():
    """Telegram IDs need BIGINT on PostgreSQL; SQLite stays INTEGER."""
    try:
        from db_compat import USE_POSTGRES
        return "BIGINT" if USE_POSTGRES else "INTEGER"
    except Exception:
        return "INTEGER"


def ensure_schema():
    id_type = _growth_id_type()
    statements = [
        f"""CREATE TABLE IF NOT EXISTS push_broadcasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            preset TEXT,
            message TEXT,
            attach_shop_button INTEGER DEFAULT 0,
            total INTEGER DEFAULT 0,
            sent INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            status TEXT,
            created_at TEXT,
            finished_at TEXT,
            admin_id {id_type}
        )""",
        """CREATE TABLE IF NOT EXISTS pack_usd_costs (
            pack_name TEXT PRIMARY KEY,
            usd_cost REAL,
            markup_pct REAL DEFAULT 0,
            markup_uah REAL DEFAULT 0,
            region TEXT DEFAULT 'UA'
        )""",
        f"""CREATE TABLE IF NOT EXISTS cart_reminders (
            user_id {id_type} PRIMARY KEY,
            last_reminded_at TEXT,
            last_cart_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS checkin_streaks (
            user_id {id_type} PRIMARY KEY,
            streak INTEGER DEFAULT 0,
            last_checkin_date TEXT,
            last_reward_at TEXT,
            last_reward_streak INTEGER DEFAULT 0
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_rewards (
            referred_id {id_type} PRIMARY KEY,
            referrer_id {id_type},
            rewarded_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS order_growth_rewards (
            order_id TEXT PRIMARY KEY,
            cart_bonus_awarded INTEGER DEFAULT 0,
            referral_awarded INTEGER DEFAULT 0,
            processed_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS order_delay_notices (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            sent_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS refund_awaiting (
            user_id {id_type} PRIMARY KEY,
            order_id TEXT,
            created_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS refund_requests (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            username TEXT,
            card_number TEXT,
            status TEXT,
            created_at TEXT,
            resolved_at TEXT,
            resolved_by {id_type}
        )""",
        f"""CREATE TABLE IF NOT EXISTS review_reminders (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            reminders_sent INTEGER DEFAULT 0,
            last_sent_at TEXT,
            dismissed INTEGER DEFAULT 0
        )""",
        f"""CREATE TABLE IF NOT EXISTS review_pending (
            user_id {id_type} PRIMARY KEY,
            order_id TEXT,
            rating INTEGER,
            created_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_balances (
            user_id {id_type} PRIMARY KEY,
            balance_uah REAL DEFAULT 0,
            total_earned_uah REAL DEFAULT 0,
            total_withdrawn_uah REAL DEFAULT 0,
            updated_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_earnings (
            order_id TEXT PRIMARY KEY,
            referred_id {id_type},
            referrer_id {id_type},
            order_amount REAL DEFAULT 0,
            margin_uah REAL DEFAULT 0,
            reward_uah REAL DEFAULT 0,
            owner_net_uah REAL DEFAULT 0,
            created_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id {id_type},
            amount_uah REAL,
            card_number TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            processed_at TEXT,
            admin_id {id_type}
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_withdraw_awaiting (
            user_id {id_type} PRIMARY KEY,
            created_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS saved_player_ids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id {id_type},
            player_id TEXT,
            label TEXT,
            last_used_at TEXT,
            created_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS order_gifts (
            order_id TEXT PRIMARY KEY,
            is_gift INTEGER DEFAULT 1,
            gift_note TEXT DEFAULT '',
            created_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS price_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id {id_type},
            alert_type TEXT,
            pack_key TEXT,
            baseline_price REAL DEFAULT 0,
            active INTEGER DEFAULT 1,
            created_at TEXT,
            last_notified_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS referral_order_holds (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            amount_uah REAL DEFAULT 0,
            status TEXT DEFAULT 'held',
            created_at TEXT,
            refunded_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS dormant_winback_reminders (
            user_id {id_type} PRIMARY KEY,
            last_sent_at TEXT,
            last_order_id TEXT
        )""",
    ]
    for sql in statements:
        try:
            _db_exec(sql)
        except Exception as exc:
            logging.warning(f"growth schema create failed: {exc}")
    _ensure_column("user_bonuses", "min_amount", "INTEGER DEFAULT 0")
    _ensure_column("reviews", "order_id", "TEXT")
    _ensure_column("reviews", "rating", "INTEGER")
    _ensure_column("reviews", "user_id", id_type)
    _ensure_column("orders", "referral_paid_uah", "REAL DEFAULT 0")
    _ensure_column("orders", "original_amount", "REAL DEFAULT 0")
    _ensure_column("push_broadcasts", "audience_segment", "TEXT")
    _ensure_column("push_broadcasts", "utm_source", "TEXT")
    for sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_player_user_pid ON saved_player_ids(user_id, player_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_price_alerts_user_type_pack ON price_alerts(user_id, alert_type, pack_key)",
    ):
        try:
            _db_exec(sql)
        except Exception as exc:
            logging.warning(f"growth schema index failed: {exc}")
    seed_default_usd_costs()


def init_growth_tables():
    """Idempotent growth schema bootstrap used by tests and startup."""
    ensure_schema()


def gift_pack_names():
    gifts = _ctx.get("gift_packs") or {}
    if isinstance(gifts, dict):
        return set(gifts.keys())
    return {str(item) for item in gifts}


def is_active_cart_pack(pack) -> bool:
    """Sellable cart rows only. Discontinued old Telegram gifts never count."""
    name = str(pack or "").strip()
    if not name or name in gift_pack_names():
        return False
    known = _ctx.get("all_packs") or {}
    if known and name not in known:
        return False
    return True


def purge_discontinued_cart_gifts():
    purge = _ctx.get("purge_discontinued_cart_gifts")
    if purge:
        try:
            return purge()
        except Exception as exc:
            logging.warning(f"discontinued gift cart purge failed: {exc}")
            return 0
    gifts = tuple(gift_pack_names())
    if not gifts:
        return 0
    placeholders = ",".join("?" for _ in gifts)
    try:
        _db_exec(f"DELETE FROM cart WHERE pack IN ({placeholders})", gifts)
    except Exception as exc:
        logging.warning(f"discontinued gift cart purge failed: {exc}")
        return 0
    return 0


def is_auto_pricing_pack(pack):
    """Auto-pricing applies only to PUBG packs, never Telegram gifts/Stars/Premium."""
    name = str(pack or "")
    if not name or name in gift_pack_names():
        return False
    pubg = _ctx.get("pubg_packs")
    if isinstance(pubg, dict) and pubg:
        return name in pubg
    packs = _ctx.get("all_packs") or {}
    return name in packs and name not in gift_pack_names()


def seed_default_usd_costs():
    packs = _ctx.get("pubg_packs") or _ctx.get("all_packs") or {}
    if not packs:
        return
    for gift in gift_pack_names():
        try:
            _db_exec("DELETE FROM pack_usd_costs WHERE pack_name=?", (gift,))
        except Exception:
            pass
    existing = set()
    try:
        existing = {r[0] for r in _db_query("SELECT pack_name FROM pack_usd_costs")}
    except Exception:
        return
    default_markup = _parse_float(_get_setting("auto_pricing_default_markup_pct", "18"), 18.0)
    for pack, uah in packs.items():
        if pack in existing or not is_auto_pricing_pack(pack):
            continue
        usd = round(max(0.1, float(uah) / 42.0), 2)
        try:
            _db_exec(
                "INSERT OR IGNORE INTO pack_usd_costs (pack_name, usd_cost, markup_pct, markup_uah, region) VALUES (?,?,?,?,?)",
                (pack, usd, default_markup, 0, "UA"),
            )
        except Exception:
            pass


# ── Audience / push broadcasts ──────────────────────────────────────────────

AUDIENCE_SEGMENTS = (
    {"id": "all", "label": "Усі користувачі"},
    {"id": "prime_premium", "label": "Покупці Prime / Telegram Premium"},
    {"id": "dormant", "label": "Сплячі покупці (немає замовлень 14+ днів)"},
    {"id": "cart", "label": "Користувачі з товарами в кошику"},
    {"id": "price_alerts", "label": "Підписники зниження цін / Royal Pass"},
    {"id": "utm", "label": "За джерелом трафіку (UTM)"},
)


def _banned_ids():
    banned = set()
    try:
        for row in _db_query("SELECT user_id FROM banned_users"):
            bid = _parse_int(row[0], 0) or 0
            if bid:
                banned.add(bid)
    except Exception:
        pass
    return banned


def collect_all_audience_ids():
    uids = set()
    for table, col in AUDIENCE_SOURCES:
        try:
            rows = _db_query(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL")
        except Exception:
            continue
        for row in rows:
            uid = _parse_int(row[0], 0) or 0
            if uid > 0:
                uids.add(uid)
    uids -= _banned_ids()
    return uids


def _ids_from_query(sql, params=()):
    found = set()
    try:
        rows = _db_query(sql, params)
    except Exception:
        return found
    for row in rows or []:
        uid = _parse_int(row[0], 0) or 0
        if uid > 0:
            found.add(uid)
    return found


def _prime_premium_buyer_ids():
    return _ids_from_query(
        "SELECT DISTINCT chat_id FROM orders WHERE status='done' AND ("
        "pack LIKE '%Prime%' OR pack LIKE '%Telegram Premium%')"
    )


def _cart_user_ids():
    return _ids_from_query("SELECT DISTINCT user_id FROM cart WHERE user_id IS NOT NULL")


def _price_alert_subscriber_ids():
    return _ids_from_query(
        "SELECT DISTINCT user_id FROM price_alerts WHERE active=1 AND alert_type IN ('price_drop','new_rp')"
    )


def _utm_user_ids(source):
    wanted = str(source or "").strip()
    if not wanted:
        return set()
    if wanted.lower() in ("organic", "none", "-"):
        return _ids_from_query(
            "SELECT user_id FROM user_profile WHERE acquisition_source IS NULL OR acquisition_source=''"
        )
    return _ids_from_query(
        "SELECT user_id FROM user_profile WHERE acquisition_source=?",
        (wanted,),
    )


def dormant_buyer_ids(min_days=14, now=None):
    now = now or datetime.now()
    done_ids = _ids_from_query("SELECT DISTINCT chat_id FROM orders WHERE status='done'")
    last_by_user = {}
    try:
        rows = _db_query("SELECT chat_id, created_at FROM orders WHERE chat_id IS NOT NULL")
    except Exception:
        rows = []
    for chat_id, created_at in rows or []:
        uid = _parse_int(chat_id, 0) or 0
        stamp = _parse_dt(created_at)
        if uid <= 0 or not stamp:
            continue
        prev = last_by_user.get(uid)
        if prev is None or stamp > prev:
            last_by_user[uid] = stamp
    dormant = set()
    min_days = max(1, int(min_days or 14))
    for uid in done_ids:
        last = last_by_user.get(uid)
        if not last:
            continue
        age_days = (now - last).total_seconds() / 86400.0
        if age_days >= min_days:
            dormant.add(uid)
    return dormant


def collect_audience_ids(segment="all", utm_source=""):
    segment = str(segment or "all").strip().lower() or "all"
    base = collect_all_audience_ids()
    if segment in ("", "all"):
        return base
    if segment == "prime_premium":
        chosen = _prime_premium_buyer_ids()
    elif segment == "dormant":
        chosen = dormant_buyer_ids(14)
    elif segment == "cart":
        chosen = _cart_user_ids()
    elif segment in ("price_alerts", "price_drop", "rp"):
        chosen = _price_alert_subscriber_ids()
    elif segment == "utm":
        chosen = _utm_user_ids(utm_source)
    else:
        return base
    chosen -= _banned_ids()
    return base & chosen if segment != "utm" else (chosen - _banned_ids())


def list_audience_segments():
    return [dict(item) for item in AUDIENCE_SEGMENTS]


def audience_count(segment="all", utm_source=""):
    return len(collect_audience_ids(segment=segment, utm_source=utm_source))


def list_presets():
    return [dict(p) for p in PUSH_PRESETS]


def shop_button_markup():
    url = _miniapp_url()
    if not url:
        return None
    return {"inline_keyboard": [[{"text": "🌸 Відкрити магазин UC", "web_app": {"url": url}}]]}


def classify_tg_error(exc):
    text = str(exc).lower()
    body = ""
    code = getattr(exc, "code", None)
    if isinstance(exc, urllib.error.HTTPError):
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        text = f"{text} {body.lower()}"
        code = exc.code
    retry_after = 0
    if "retry after" in text or code == 429:
        retry_after = 1
        try:
            payload = json.loads(body) if body else {}
            retry_after = int((payload.get("parameters") or {}).get("retry_after") or 1)
        except Exception:
            retry_after = 1
        return "retry", retry_after
    blocked_markers = (
        "bot was blocked",
        "user is deactivated",
        "chat not found",
        "forbidden",
        "peer_id_invalid",
        "bot can't initiate",
        "have no rights",
    )
    if code == 403 or any(m in text for m in blocked_markers):
        return "blocked", 0
    return "failed", 0


def _localize_outgoing(chat_id, text, markup):
    try:
        import i18n as _i18n
        lang = _i18n.get_user_lang(chat_id)
        text = _i18n.localize_text(text, lang)
        if isinstance(markup, dict) and markup.get("inline_keyboard"):
            rows = []
            for row in markup.get("inline_keyboard") or []:
                new_row = []
                for btn in row:
                    item = dict(btn)
                    if item.get("text"):
                        item["text"] = _i18n.localize_text(item["text"], lang)
                    new_row.append(item)
                rows.append(new_row)
            markup = dict(markup)
            markup["inline_keyboard"] = rows
    except Exception:
        pass
    return text, markup


def send_telegram_message(chat_id, text, attach_shop_button=False, timeout=8, reply_markup=None, parse_mode=None):
    token = _ctx.get("bot_token") or ""
    sender = _ctx.get("telegram_sender")
    markup = reply_markup if reply_markup is not None else (shop_button_markup() if attach_shop_button else None)
    text, markup = _localize_outgoing(chat_id, text, markup)
    if sender:
        return sender(chat_id, text, markup)
    if not token:
        return False, "failed", "missing token"
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if markup:
        payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        parsed = json.loads(raw) if raw else {}
        if parsed.get("ok"):
            return True, "sent", ""
        desc = str(parsed.get("description") or "send failed")
        kind, _ = classify_tg_error(Exception(desc))
        return False, kind, desc
    except Exception as exc:
        kind, retry_after = classify_tg_error(exc)
        if kind == "retry":
            time.sleep(min(max(retry_after, 1), 30))
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                parsed = json.loads(raw) if raw else {}
                if parsed.get("ok"):
                    return True, "sent", ""
            except Exception as exc2:
                kind2, _ = classify_tg_error(exc2)
                return False, kind2 if kind2 != "retry" else "failed", str(exc2)
        return False, kind if kind != "retry" else "failed", str(exc)


def resolve_admin_chat_id(session_user_id):
    uid = _parse_int(session_user_id, 0) or 0
    if uid > 0:
        return uid
    return _owner_id()


def send_test_push(session_user_id, message, attach_shop_button=False):
    text = (message or "").strip()
    if not text:
        return {"ok": False, "error": "Повідомлення порожнє"}
    chat_id = resolve_admin_chat_id(session_user_id)
    if not chat_id:
        return {"ok": False, "error": "Не вдалося визначити Telegram ID адміна"}
    ok, kind, detail = send_telegram_message(chat_id, text, attach_shop_button=attach_shop_button)
    if ok:
        return {"ok": True, "message": "Тестове повідомлення надіслано вам у Telegram", "chat_id": chat_id}
    return {"ok": False, "error": f"Не вдалося надіслати тест ({kind}): {detail}", "chat_id": chat_id}


def _history_row(row):
    return {
        "id": row[0],
        "preset": row[1] or "",
        "message": row[2] or "",
        "attach_shop_button": bool(row[3]),
        "total": row[4] or 0,
        "sent": row[5] or 0,
        "blocked": row[6] or 0,
        "failed": row[7] or 0,
        "status": row[8] or "",
        "created_at": (row[9] or "")[:16],
        "finished_at": (row[10] or "")[:16],
        "admin_id": row[11] or 0,
    }


def list_broadcast_history(limit=12):
    try:
        rows = _db_query(
            "SELECT id, preset, message, attach_shop_button, total, sent, blocked, failed, status, created_at, finished_at, admin_id "
            "FROM push_broadcasts ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
    except Exception:
        return []
    return [_history_row(r) for r in rows]


def get_broadcast_status():
    with _broadcast_lock:
        state = dict(_broadcast_state)
    latest = list_broadcast_history(1)
    state["latest"] = latest[0] if latest else None
    return state


def _set_broadcast_state(**kwargs):
    with _broadcast_lock:
        _broadcast_state.update(kwargs)


def _run_broadcast(broadcast_id, message, attach_shop_button, uids):
    total = len(uids)
    sent = blocked = failed = 0
    _set_broadcast_state(running=True, id=broadcast_id, total=total, sent=0, blocked=0, failed=0, status="running")
    delay = 1.0 / 20.0
    try:
        for uid in uids:
            ok, kind, _detail = send_telegram_message(uid, message, attach_shop_button=attach_shop_button)
            if ok:
                sent += 1
            elif kind == "blocked":
                blocked += 1
            else:
                failed += 1
            _set_broadcast_state(sent=sent, blocked=blocked, failed=failed)
            try:
                _db_exec(
                    "UPDATE push_broadcasts SET sent=?, blocked=?, failed=?, total=? WHERE id=?",
                    (sent, blocked, failed, total, broadcast_id),
                )
            except Exception:
                pass
            time.sleep(delay)
        status = "done"
    except Exception as exc:
        logging.warning(f"broadcast worker failed: {exc}")
        status = "failed"
    finished = _now()
    try:
        _db_exec(
            "UPDATE push_broadcasts SET sent=?, blocked=?, failed=?, total=?, status=?, finished_at=? WHERE id=?",
            (sent, blocked, failed, total, status, finished, broadcast_id),
        )
    except Exception:
        pass
    _set_broadcast_state(running=False, sent=sent, blocked=blocked, failed=failed, status=status)


def start_broadcast(message, attach_shop_button=False, preset="", admin_id=0, wait=False, segment="all", utm_source=""):
    text = (message or "").strip()
    if not text:
        return {"ok": False, "error": "Повідомлення порожнє"}
    if len(text) > 3500:
        return {"ok": False, "error": "Повідомлення задовге"}
    segment = str(segment or "all").strip().lower() or "all"
    utm_source = str(utm_source or "").strip()
    with _broadcast_lock:
        if _broadcast_state.get("running"):
            return {"ok": False, "error": "Розсилка вже виконується. Зачекайте завершення."}
        _broadcast_state["running"] = True
        _broadcast_state["status"] = "starting"
    uids = sorted(collect_audience_ids(segment=segment, utm_source=utm_source))
    try:
        try:
            cur = _db_exec(
                "INSERT INTO push_broadcasts (preset, message, attach_shop_button, total, sent, blocked, failed, status, created_at, finished_at, admin_id, audience_segment, utm_source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (preset or "custom", text, 1 if attach_shop_button else 0, len(uids), 0, 0, 0, "running", _now(), "", int(admin_id or 0), segment, utm_source),
            )
        except Exception:
            cur = _db_exec(
                "INSERT INTO push_broadcasts (preset, message, attach_shop_button, total, sent, blocked, failed, status, created_at, finished_at, admin_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (preset or "custom", text, 1 if attach_shop_button else 0, len(uids), 0, 0, 0, "running", _now(), "", int(admin_id or 0)),
            )
        broadcast_id = getattr(cur, "lastrowid", None)
        if not broadcast_id:
            row = _db_query_one("SELECT id FROM push_broadcasts ORDER BY id DESC LIMIT 1")
            broadcast_id = row[0] if row else 0
    except Exception as exc:
        _set_broadcast_state(running=False, status="failed")
        return {"ok": False, "error": f"Не вдалося записати історію розсилки: {exc}"}
    if wait:
        _run_broadcast(broadcast_id, text, attach_shop_button, uids)
        status = get_broadcast_status()
        return {
            "ok": True,
            "started": True,
            "id": broadcast_id,
            "total": status.get("total", len(uids)),
            "sent": status.get("sent", 0),
            "blocked": status.get("blocked", 0),
            "failed": status.get("failed", 0),
            "status": status.get("status"),
        }
    thread = threading.Thread(
        target=_run_broadcast,
        args=(broadcast_id, text, attach_shop_button, uids),
        daemon=True,
    )
    thread.start()
    return {
        "ok": True,
        "started": True,
        "id": broadcast_id,
        "total": len(uids),
        "message": f"Розсилку запущено. Одержувачів: {len(uids)}",
    }


# ── USD/UAH auto pricing ────────────────────────────────────────────────────

def _read_cached_rate():
    cached = _parse_float(_get_setting("usd_uah_cached", ""), None)
    cached_at = _parse_float(_get_setting("usd_uah_cached_at", ""), 0) or 0
    return cached, cached_at


def fetch_monobank_usd_uah(force=False):
    """Fetch USD/UAH from the public Monobank currency list. Independent of payment_service."""
    now = time.time()
    with _rate_lock:
        mem_rate = _rate_mem.get("rate")
        mem_at = _rate_mem.get("fetched_at") or 0
        if not force and mem_rate and (now - mem_at) < RATE_CACHE_SECONDS:
            return {"ok": True, "rate": mem_rate, "source": _rate_mem.get("source") or "cache", "cached": True}
    cached, cached_at = _read_cached_rate()
    if not force and cached and (now - cached_at) < RATE_CACHE_SECONDS:
        with _rate_lock:
            _rate_mem.update({"rate": cached, "fetched_at": cached_at, "source": "cache"})
        return {"ok": True, "rate": cached, "source": "cache", "cached": True}

    fetcher = _ctx.get("currency_fetcher")
    try:
        if fetcher:
            payload = fetcher()
        else:
            req = urllib.request.Request(MONOBANK_CURRENCY_URL, headers={"User-Agent": "NezukoUCShop/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        rate = None
        for item in payload or []:
            if int(item.get("currencyCodeA") or 0) == USD_ISO and int(item.get("currencyCodeB") or 0) == UAH_ISO:
                rate = item.get("rateSell") or item.get("rateCross") or item.get("rateBuy")
                break
        rate = _parse_float(rate, None)
        if not rate or rate <= 0:
            raise ValueError("USD/UAH pair not found")
        _set_setting("usd_uah_cached", str(rate))
        _set_setting("usd_uah_cached_at", str(now))
        with _rate_lock:
            _rate_mem.update({"rate": rate, "fetched_at": now, "source": "monobank"})
        return {"ok": True, "rate": rate, "source": "monobank", "cached": False}
    except Exception as exc:
        logging.warning(f"USD/UAH fetch failed: {exc}")
        if cached:
            return {"ok": True, "rate": cached, "source": "cache_fallback", "cached": True, "error": str(exc)}
        manual = _parse_float(_get_setting("usd_uah_manual", ""), None)
        if manual:
            return {"ok": True, "rate": manual, "source": "manual_fallback", "cached": True, "error": str(exc)}
        return {"ok": False, "error": "Не вдалося отримати курс USD/UAH", "detail": str(exc)}


def effective_usd_uah_rate():
    manual = _parse_float(_get_setting("usd_uah_manual", ""), None)
    use_manual = _get_setting("usd_uah_use_manual", "0") == "1"
    if use_manual and manual and manual > 0:
        return {"ok": True, "rate": manual, "source": "manual"}
    fetched = fetch_monobank_usd_uah()
    if fetched.get("ok"):
        return fetched
    if manual and manual > 0:
        return {"ok": True, "rate": manual, "source": "manual_fallback"}
    return fetched


def auto_pricing_enabled():
    return _get_setting("auto_pricing_enabled", "0") == "1"


def round_up_to_step(value, step):
    step = max(1, int(step or 1))
    return int(math.ceil(float(value) / step) * step)


def get_pack_cost_row(pack):
    try:
        return _db_query_one(
            "SELECT usd_cost, markup_pct, markup_uah, region FROM pack_usd_costs WHERE pack_name=?",
            (pack,),
        )
    except Exception:
        return None


def load_pack_cost_map():
    costs = {}
    try:
        rows = _db_query(
            "SELECT pack_name, usd_cost, markup_pct, markup_uah, region FROM pack_usd_costs"
        )
    except Exception:
        return costs
    for row in rows or []:
        if row and row[0] is not None:
            costs[row[0]] = (row[1], row[2], row[3], row[4])
    return costs


def load_price_override_map():
    overrides = {}
    try:
        rows = _db_query("SELECT pack_name, price FROM price_overrides")
    except Exception:
        return overrides
    for row in rows or []:
        if row and row[0] is not None:
            overrides[row[0]] = int(row[1])
    return overrides


def calculate_pack_price_from_row(pack, row, rate=None, step=None):
    if not is_auto_pricing_pack(pack) or not row:
        return None
    usd_cost = _parse_float(row[0], None)
    if usd_cost is None or usd_cost <= 0:
        return None
    if rate is None:
        info = effective_usd_uah_rate()
        if not info.get("ok"):
            return None
        rate = info["rate"]
    markup_pct = _parse_float(row[1], 0) or 0
    markup_uah = _parse_float(row[2], 0) or 0
    cost_uah = usd_cost * float(rate)
    raw = cost_uah * (1.0 + markup_pct / 100.0) + markup_uah
    if step is None:
        step = _parse_int(_get_setting("auto_pricing_round_step", "5"), 5) or 5
    price = max(1, round_up_to_step(raw, step))
    profit = round(price - cost_uah, 2)
    margin_pct = round((profit / price) * 100, 1) if price else 0
    return {
        "pack": pack,
        "usd_cost": usd_cost,
        "markup_pct": markup_pct,
        "markup_uah": markup_uah,
        "region": row[3] or "UA",
        "rate": float(rate),
        "cost_uah": round(cost_uah, 2),
        "raw_price": round(raw, 2),
        "price": price,
        "profit_uah": profit,
        "margin_pct": margin_pct,
        "below_cost": profit < 0,
    }


def calculate_pack_price(pack, rate=None):
    if not is_auto_pricing_pack(pack):
        return None
    return calculate_pack_price_from_row(pack, get_pack_cost_row(pack), rate=rate)


def auto_price_for_pack(pack):
    if not auto_pricing_enabled():
        return None
    calc = calculate_pack_price(pack)
    if not calc:
        return None
    return int(calc["price"])


def calculate_all_pack_prices(rate=None):
    """Compute auto-price details for every PUBG pack with one pack_usd_costs SELECT."""
    if rate is None:
        info = effective_usd_uah_rate()
        if not info.get("ok"):
            return {}
        rate = info["rate"]
    try:
        rate = float(rate)
    except Exception:
        return {}
    if rate <= 0:
        return {}
    step = _parse_int(_get_setting("auto_pricing_round_step", "5"), 5) or 5
    costs = load_pack_cost_map()
    packs = _ctx.get("pubg_packs") or _ctx.get("all_packs") or {}
    result = {}
    for pack in packs:
        if not is_auto_pricing_pack(pack):
            continue
        calc = calculate_pack_price_from_row(pack, costs.get(pack), rate=rate, step=step)
        if calc:
            result[pack] = calc
    return result


def auto_prices_map():
    """Compute auto-prices for PUBG packs that have a USD cost, using one SELECT."""
    if not auto_pricing_enabled():
        return {}
    calcs = calculate_all_pack_prices()
    result = {}
    for pack, calc in (calcs or {}).items():
        price = calc.get("price") if isinstance(calc, dict) else None
        if price:
            result[pack] = int(price)
    return result


def get_auto_pricing_config():
    rate_info = effective_usd_uah_rate()
    packs = _ctx.get("pubg_packs") or _ctx.get("all_packs") or {}
    costs = load_pack_cost_map()
    overrides = load_price_override_map()
    rate = rate_info.get("rate") if rate_info.get("ok") else None
    step = _parse_int(_get_setting("auto_pricing_round_step", "5"), 5) or 5
    items = []
    for pack in packs:
        if not is_auto_pricing_pack(pack):
            continue
        row = costs.get(pack)
        calc = calculate_pack_price_from_row(pack, row, rate=rate, step=step) if rate is not None else None
        items.append({
            "pack": pack,
            "usd_cost": (row[0] if row else None),
            "markup_pct": (row[1] if row else None),
            "markup_uah": (row[2] if row else None),
            "region": (row[3] if row else "UA"),
            "calc": calc,
            "has_manual_override": pack in overrides,
            "manual_price": overrides.get(pack),
        })
    return {
        "ok": True,
        "enabled": auto_pricing_enabled(),
        "round_step": step,
        "default_markup_pct": _parse_float(_get_setting("auto_pricing_default_markup_pct", "18"), 18.0),
        "manual_rate": _parse_float(_get_setting("usd_uah_manual", ""), None),
        "use_manual_rate": _get_setting("usd_uah_use_manual", "0") == "1",
        "rate": rate_info.get("rate"),
        "rate_source": rate_info.get("source"),
        "rate_ok": bool(rate_info.get("ok")),
        "packs": items,
    }


def upsert_pack_usd_costs(rows):
    if not rows:
        return
    placeholders = ",".join(["(?,?,?,?,?)"] * len(rows))
    params = []
    for pack, usd, markup_pct, markup_uah, region in rows:
        params.extend([pack, usd, markup_pct, markup_uah, region])
    _db_exec(
        "INSERT OR REPLACE INTO pack_usd_costs (pack_name, usd_cost, markup_pct, markup_uah, region) VALUES "
        + placeholders,
        tuple(params),
    )


def save_auto_pricing_config(data):
    if "enabled" in data:
        _set_setting("auto_pricing_enabled", "1" if data.get("enabled") else "0")
    if "round_step" in data:
        step = _parse_int(data.get("round_step"), None)
        if step not in (1, 5, 10):
            return {"ok": False, "error": "Крок округлення має бути 1, 5 або 10"}
        _set_setting("auto_pricing_round_step", str(step))
    if "default_markup_pct" in data:
        pct = _parse_float(data.get("default_markup_pct"), None)
        if pct is None or pct < 0 or pct > 300:
            return {"ok": False, "error": "Невірна націнка"}
        _set_setting("auto_pricing_default_markup_pct", str(pct))
    if "use_manual_rate" in data:
        _set_setting("usd_uah_use_manual", "1" if data.get("use_manual_rate") else "0")
    if "manual_rate" in data:
        rate = _parse_float(data.get("manual_rate"), None)
        if rate is not None:
            if rate <= 0 or rate > 200:
                return {"ok": False, "error": "Невірний ручний курс"}
            _set_setting("usd_uah_manual", str(rate))
    packs = data.get("packs")
    known = _ctx.get("all_packs") or {}
    upserts = []
    if isinstance(packs, list):
        for item in packs:
            pack = str(item.get("pack") or "")
            if pack not in known or not is_auto_pricing_pack(pack):
                continue
            usd = _parse_float(item.get("usd_cost"), None)
            markup_pct = _parse_float(item.get("markup_pct"), 0) or 0
            markup_uah = _parse_float(item.get("markup_uah"), 0) or 0
            region = str(item.get("region") or "UA")[:16]
            if usd is None or usd <= 0:
                continue
            upserts.append((pack, usd, markup_pct, markup_uah, region))
    upsert_pack_usd_costs(upserts)
    if data.get("refresh_rate"):
        fetch_monobank_usd_uah(force=True)
    try:
        trigger = _ctx.get("trigger_price_drop_check_async")
        if trigger:
            trigger()
        else:
            check_and_notify_price_drops()
    except Exception as exc:
        logging.warning(f"price drop check after auto-pricing failed: {exc}")
    invalidate = _ctx.get("invalidate_prices_cache")
    if invalidate:
        try:
            invalidate()
        except Exception as exc:
            logging.warning(f"prices cache invalidation after auto-pricing failed: {exc}")
    return get_auto_pricing_config()


# ── Points cap / cart upsell ────────────────────────────────────────────────

_growth_settings_lock = threading.Lock()
_growth_settings_cache = {"at": 0.0, "payload": None}
GROWTH_SETTINGS_TTL_SEC = 45


def invalidate_public_settings_cache():
    with _growth_settings_lock:
        _growth_settings_cache["payload"] = None
        _growth_settings_cache["at"] = 0.0


def growth_public_settings():
    now = time.time()
    with _growth_settings_lock:
        cached = _growth_settings_cache.get("payload")
        if cached is not None and (now - float(_growth_settings_cache.get("at") or 0)) < GROWTH_SETTINGS_TTL_SEC:
            return dict(cached)
    payload = _build_growth_public_settings()
    with _growth_settings_lock:
        _growth_settings_cache["payload"] = dict(payload)
        _growth_settings_cache["at"] = time.time()
    return dict(payload)


def _build_growth_public_settings():
    return {
        "cart_upsell_threshold": _parse_int(_get_setting("cart_upsell_threshold", "200"), 200) or 200,
        "cart_upsell_bonus_points": _parse_int(_get_setting("cart_upsell_bonus_points", "15"), 15) or 15,
        "points_discount_cap_pct": _parse_int(_get_setting("points_discount_cap_pct", "15"), 15) or 15,
        "points_per_uah": _parse_int(_get_setting("points_per_uah", "10"), 10) or 10,
        "checkin_goal_days": _parse_int(_get_setting("checkin_goal_days", "7"), 7) or 7,
        "checkin_bonus_pct": _parse_int(_get_setting("checkin_bonus_pct", "3"), 3) or 3,
        "checkin_min_order": _parse_int(_get_setting("checkin_min_order", "100"), 100) or 100,
        "abandoned_cart_delay_min": _parse_int(_get_setting("abandoned_cart_delay_min", "45"), 45) or 45,
        "abandoned_cart_cooldown_hours": _parse_int(_get_setting("abandoned_cart_cooldown_hours", "24"), 24) or 24,
        "order_delay_notice_enabled": 1 if _get_setting("order_delay_notice_enabled", "1") != "0" else 0,
        "order_delay_notice_min": _parse_int(_get_setting("order_delay_notice_min", "5"), 5) or 5,
        "order_delay_notice_text": _get_setting("order_delay_notice_text", DEFAULT_ORDER_DELAY_NOTICE) or DEFAULT_ORDER_DELAY_NOTICE,
        "review_reminder_enabled": 1 if _get_setting("review_reminder_enabled", "1") != "0" else 0,
        "review_reminder_interval_min": _parse_int(_get_setting("review_reminder_interval_min", "30"), 30) or 30,
        "review_reminder_max_count": _parse_int(_get_setting("review_reminder_max_count", "2"), 2) or 2,
        "referral_margin_pct": _setting_float("referral_margin_pct", 10.0),
        "referral_max_orders": _parse_int(_get_setting("referral_max_orders", "5"), 5) or 5,
        "referral_max_uah": _setting_float("referral_max_uah", 50.0),
        "referral_min_withdraw_uah": _setting_float("referral_min_withdraw_uah", 50.0),
        "referral_fallback_margin_pct": _setting_float("referral_fallback_margin_pct", 20.0),
        "price_drop_alert_min_uah": _parse_int(_get_setting("price_drop_alert_min_uah", "10"), 10) or 10,
        "paid_wheel_price": _parse_int(_get_setting("paid_wheel_price", "40"), 40) or 40,
    }


def save_growth_settings(data):
    mapping = {
        "cart_upsell_threshold": (1, 100000),
        "cart_upsell_bonus_points": (0, 10000),
        "points_discount_cap_pct": (0, 50),
        "points_per_uah": (1, 1000),
        "checkin_goal_days": (2, 30),
        "checkin_bonus_pct": (1, 20),
        "checkin_min_order": (1, 100000),
        "abandoned_cart_delay_min": (30, 180),
        "abandoned_cart_cooldown_hours": (6, 168),
        "order_delay_notice_min": (1, 120),
        "review_reminder_interval_min": (5, 180),
        "review_reminder_max_count": (1, 5),
        "referral_max_orders": (1, 100),
        "price_drop_alert_min_uah": (1, 10000),
        "paid_wheel_price": (1, 100000),
    }
    float_mapping = {
        "referral_margin_pct": (0.0, 100.0),
        "referral_max_uah": (0.0, 100000.0),
        "referral_min_withdraw_uah": (1.0, 100000.0),
        "referral_fallback_margin_pct": (0.0, 100.0),
    }
    for key, (lo, hi) in mapping.items():
        if key not in data:
            continue
        val = _parse_int(data.get(key), None)
        if val is None or val < lo or val > hi:
            return {"ok": False, "error": f"Невірне значення: {key}"}
        _set_setting(key, str(val))
    for key, (lo, hi) in float_mapping.items():
        if key not in data:
            continue
        val = _parse_float(data.get(key), None)
        if val is None or val < lo or val > hi:
            return {"ok": False, "error": f"Невірне значення: {key}"}
        _set_setting(key, str(round(float(val), 2)))
    if "review_reminder_enabled" in data:
        enabled = data.get("review_reminder_enabled")
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
        _set_setting("review_reminder_enabled", "1" if enabled else "0")
    if "order_delay_notice_enabled" in data:
        enabled = data.get("order_delay_notice_enabled")
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
        _set_setting("order_delay_notice_enabled", "1" if enabled else "0")
    if "order_delay_notice_text" in data:
        text = str(data.get("order_delay_notice_text") or "").strip()
        if not text:
            return {"ok": False, "error": "Текст повідомлення про затримку порожній"}
        if len(text) > 1000:
            return {"ok": False, "error": "Текст повідомлення про затримку задовгий"}
        _set_setting("order_delay_notice_text", text)
    invalidate_public_settings_cache()
    return {"ok": True, "settings": growth_public_settings()}


def points_discount_quote(user_id, order_total, points_to_spend):
    settings = growth_public_settings()
    cap_pct = max(0, settings["points_discount_cap_pct"])
    rate = max(1, settings["points_per_uah"])
    total = max(0, int(order_total or 0))
    want = max(0, _parse_int(points_to_spend, 0) or 0)
    balance = 0
    getter = _ctx.get("get_points")
    if getter:
        balance = int(getter(user_id) or 0)
    spend = min(want, balance)
    max_uah = int(total * cap_pct / 100)
    uah_from_points = spend // rate
    discount_uah = min(uah_from_points, max_uah, max(0, total - 1) if total else 0)
    points_used = discount_uah * rate
    final_price = max(1, total - discount_uah) if total else 0
    return {
        "points_used": points_used,
        "discount_uah": discount_uah,
        "final_price": final_price,
        "cap_pct": cap_pct,
        "max_discount_uah": max_uah,
        "points_per_uah": rate,
        "balance": balance,
    }


def _exec_rowcount(result):
    try:
        return int(getattr(result, "rowcount", -1))
    except (TypeError, ValueError):
        return -1


def apply_points_discount(user_id, order_total, points_to_spend):
    quote = points_discount_quote(user_id, order_total, points_to_spend)
    used = int(quote.get("points_used") or 0)
    want = max(0, _parse_int(points_to_spend, 0) or 0)
    rate = int(quote.get("points_per_uah") or 10)
    max_uah = int(quote.get("max_discount_uah") or 0)
    if want > 0 and max_uah > 0 and want >= rate and (
        used == 0 or int(quote.get("balance") or 0) < min(want, max_uah * rate)
    ):
        failed = dict(quote)
        failed["ok"] = False
        failed["error"] = "Недостатньо балів"
        failed["points_used"] = 0
        failed["discount_uah"] = 0
        failed["final_price"] = max(0, int(order_total or 0))
        return failed
    if used > 0:
        cur = _db_exec(
            "UPDATE user_points SET points = points - ? WHERE user_id = ? AND points >= ?",
            (used, user_id, used),
        )
        if _exec_rowcount(cur) != 1:
            failed = dict(quote)
            failed["ok"] = False
            failed["error"] = "Недостатньо балів"
            failed["points_used"] = 0
            failed["discount_uah"] = 0
            failed["final_price"] = max(0, int(order_total or 0))
            return failed
        try:
            _db_exec(
                "INSERT INTO user_points_tx (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
                (user_id, -used, "Знижка балами на замовлення", _now()),
            )
        except Exception as exc:
            logging.warning(f"points tx log failed: {exc}")
    quote["ok"] = True
    return quote


def cart_progress_for_user(user_id):
    settings = growth_public_settings()
    threshold = settings["cart_upsell_threshold"]
    bonus = settings["cart_upsell_bonus_points"]
    price_fn = _ctx.get("get_effective_price")
    bulk_fn = _ctx.get("get_all_effective_prices")
    price_map = None
    purge_discontinued_cart_gifts()
    if bulk_fn:
        try:
            price_map = bulk_fn() or {}
        except Exception:
            price_map = None
    total = 0
    try:
        rows = _db_query("SELECT pack FROM cart WHERE user_id=?", (user_id,))
    except Exception:
        rows = []
    for row in rows:
        pack = row[0]
        if not is_active_cart_pack(pack):
            continue
        if price_map is not None and pack in price_map:
            total += int(price_map.get(pack) or 0)
        elif price_fn:
            total += int(price_fn(pack) or 0)
        else:
            total += 0
    remaining = max(0, threshold - total)
    pct = 100 if threshold <= 0 else min(100, int(total * 100 / threshold))
    reached = total >= threshold > 0
    if reached:
        text = f"Поріг зібрано! Після оплати від {threshold} грн нарахуємо +{bonus} балів на наступне замовлення."
    else:
        text = f"Додай ще на {remaining} грн і отримай +{bonus} балів на наступне замовлення"
    return {
        "cart_total": total,
        "threshold": threshold,
        "bonus_points": bonus,
        "remaining": remaining,
        "percent": pct,
        "reached": reached,
        "text": text,
        "points_cap_pct": settings["points_discount_cap_pct"],
        "points_per_uah": settings["points_per_uah"],
    }


def maybe_award_cart_upsell(order_id, user_id, amount):
    settings = growth_public_settings()
    threshold = settings["cart_upsell_threshold"]
    bonus = settings["cart_upsell_bonus_points"]
    try:
        amt = int(float(amount or 0))
    except (TypeError, ValueError):
        amt = 0
    if bonus <= 0 or amt < threshold:
        return False
    row = _db_query_one("SELECT cart_bonus_awarded FROM order_growth_rewards WHERE order_id=?", (order_id,))
    if row and row[0]:
        return False
    _add_points(user_id, bonus, f"Бонус за замовлення від {threshold} грн")
    if row:
        _db_exec("UPDATE order_growth_rewards SET cart_bonus_awarded=1, processed_at=? WHERE order_id=?", (_now(), order_id))
    else:
        _db_exec(
            "INSERT OR IGNORE INTO order_growth_rewards (order_id, cart_bonus_awarded, referral_awarded, processed_at) VALUES (?,?,?,?)",
            (order_id, 1, 0, _now()),
        )
    _send_plain(user_id, f"🎁 Дякуємо за замовлення від {threshold} грн! Нараховано +{bonus} балів.")
    return True


# ── Check-in streak ─────────────────────────────────────────────────────────

def get_checkin_status(user_id):
    settings = growth_public_settings()
    row = None
    try:
        row = _db_query_one(
            "SELECT streak, last_checkin_date, last_reward_streak FROM checkin_streaks WHERE user_id=?",
            (user_id,),
        )
    except Exception:
        row = None
    streak = int(row[0] or 0) if row else 0
    last = (row[1] or "") if row else ""
    today = _today()
    checked_today = last == today
    goal = settings["checkin_goal_days"]
    return {
        "ok": True,
        "streak": streak,
        "goal": goal,
        "checked_today": checked_today,
        "last_checkin_date": last,
        "bonus_pct": settings["checkin_bonus_pct"],
        "min_order": settings["checkin_min_order"],
        "progress_text": f"Стрік заходів: {streak}/{goal}",
    }


def perform_checkin(user_id):
    settings = growth_public_settings()
    today = _today()
    row = _db_query_one(
        "SELECT streak, last_checkin_date, last_reward_streak FROM checkin_streaks WHERE user_id=?",
        (user_id,),
    )
    if row and (row[1] or "") == today:
        status = get_checkin_status(user_id)
        status["ok"] = True
        status["already"] = True
        status["message"] = "Сьогодні відмітку вже зараховано"
        return status
    streak = 1
    last_reward_streak = int(row[2] or 0) if row else 0
    streak_broken = False
    if row and row[1]:
        try:
            last_dt = datetime.strptime(row[1], "%Y-%m-%d").date()
            diff = (datetime.now().date() - last_dt).days
            if diff == 1:
                streak = int(row[0] or 0) + 1
            else:
                streak = 1
                streak_broken = True
        except Exception:
            streak = 1
            streak_broken = True
    if streak_broken:
        last_reward_streak = 0
    if row:
        cur = _db_exec(
            "UPDATE checkin_streaks SET streak=?, last_checkin_date=?, last_reward_streak=? WHERE user_id=? AND (last_checkin_date IS NULL OR last_checkin_date != ?)",
            (streak, today, last_reward_streak, user_id, today),
        )
        if _exec_rowcount(cur) != 1:
            status = get_checkin_status(user_id)
            status["ok"] = True
            status["already"] = True
            status["message"] = "Сьогодні відмітку вже зараховано"
            return status
    else:
        try:
            _db_exec(
                "INSERT INTO checkin_streaks (user_id, streak, last_checkin_date, last_reward_at, last_reward_streak) VALUES (?,?,?,?,?)",
                (user_id, streak, today, "", 0),
            )
        except Exception:
            status = get_checkin_status(user_id)
            status["ok"] = True
            status["already"] = True
            status["message"] = "Сьогодні відмітку вже зараховано"
            return status
    awarded = None
    goal = settings["checkin_goal_days"]
    if goal > 0 and (streak - last_reward_streak) >= goal:
        pct = settings["checkin_bonus_pct"]
        min_order = settings["checkin_min_order"]
        bonus_type = f"discount_custom_{pct}"
        reward_cur = _db_exec(
            "UPDATE checkin_streaks SET last_reward_at=?, last_reward_streak=? WHERE user_id=? AND last_reward_streak=?",
            (_now(), streak, user_id, last_reward_streak),
        )
        if _exec_rowcount(reward_cur) == 1:
            _db_exec(
                "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (user_id, bonus_type, pct, 0, 0, min_order, _now()),
            )
            awarded = {
                "pct": pct,
                "min_order": min_order,
                "bonus_type": bonus_type,
            }
            _send_plain(
                user_id,
                f"🔥 Стрік {streak} днів! Знижка {pct}% на замовлення від {min_order} грн уже в бонусах.",
            )
    status = get_checkin_status(user_id)
    status["already"] = False
    status["awarded"] = awarded
    status["message"] = "Відмітку зараховано"
    return status


def bonus_min_amount_ok(bonus_id, order_amount):
    try:
        row = _db_query_one("SELECT min_amount FROM user_bonuses WHERE id=?", (bonus_id,))
    except Exception:
        return True
    if not row:
        return True
    min_amount = _parse_int(row[0], 0) or 0
    if min_amount <= 0:
        return True
    try:
        return float(order_amount or 0) >= min_amount
    except (TypeError, ValueError):
        return False


# ── Paid-order referral rewards ─────────────────────────────────────────────

def _html_escape(text):
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _cursor_lastrowid(cur):
    try:
        return int(getattr(cur, "lastrowid", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _cursor_rowcount(cur):
    try:
        return int(getattr(cur, "rowcount", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _mark_order_referral_processed(order_id):
    if not order_id:
        return
    row = _db_query_one("SELECT order_id FROM order_growth_rewards WHERE order_id=?", (order_id,))
    if row:
        _db_exec("UPDATE order_growth_rewards SET referral_awarded=1, processed_at=? WHERE order_id=?", (_now(), order_id))
    else:
        _db_exec(
            "INSERT OR IGNORE INTO order_growth_rewards (order_id, cart_bonus_awarded, referral_awarded, processed_at) VALUES (?,?,?,?)",
            (order_id, 0, 1, _now()),
        )


def resolve_pack_cost_row(item_name):
    name = str(item_name or "").strip()
    if not name:
        return None
    row = get_pack_cost_row(name)
    if row:
        return row
    try:
        rows = _db_query("SELECT pack_name, usd_cost, markup_pct, markup_uah, region FROM pack_usd_costs")
    except Exception:
        return None
    lowered = name.lower()
    exact = []
    prefix = []
    contains = []
    for pack_name, usd, markup_pct, markup_uah, region in rows or []:
        pack = str(pack_name or "")
        pack_l = pack.lower()
        rec = (usd, markup_pct, markup_uah, region)
        head = pack_l.split(" - ")[0].strip()
        if pack_l == lowered:
            exact.append(rec)
        elif pack_l.startswith(lowered) or lowered.startswith(head):
            prefix.append(rec)
        elif lowered in pack_l or (head and head in lowered):
            contains.append(rec)
    if exact:
        return exact[0]
    if prefix:
        return prefix[0]
    if len(contains) == 1:
        return contains[0]
    return None


def compute_order_margin_uah(order_amount, item_name=None):
    """Return (margin_uah, source) using pack cost or the conservative fallback percent."""
    amount = _parse_float(order_amount, 0.0) or 0.0
    if amount <= 0:
        return 0.0, "zero"
    row = resolve_pack_cost_row(item_name)
    if row:
        usd_cost = _parse_float(row[0], None)
        if usd_cost is not None and usd_cost > 0:
            rate_info = effective_usd_uah_rate()
            rate = _parse_float(rate_info.get("rate"), None) if rate_info.get("ok") else None
            if rate is not None and rate > 0:
                cost_uah = usd_cost * float(rate)
                return round(max(0.0, amount - cost_uah), 2), "cost"
    fallback_pct = max(0.0, min(100.0, _setting_float("referral_fallback_margin_pct", 20.0)))
    return round(amount * (fallback_pct / 100.0), 2), "fallback"


def _resolve_paid_order(buyer_id, order_id=None, order_amount=None, item_name=None):
    if order_id:
        row = _db_query_one(
            "SELECT id, chat_id, pack, status, amount FROM orders WHERE id=?",
            (str(order_id),),
        )
        if not row or str(row[3] or "") != "done":
            return None
        if int(row[1] or 0) != int(buyer_id):
            return None
        amount = order_amount if order_amount is not None else row[4]
        pack = item_name if item_name else row[2]
        return {"order_id": str(row[0]), "amount": amount, "pack": pack}
    row = _db_query_one(
        "SELECT id, pack, amount FROM orders WHERE chat_id=? AND status='done' ORDER BY created_at DESC LIMIT 1",
        (buyer_id,),
    )
    if not row:
        return None
    amount = order_amount if order_amount is not None else row[2]
    pack = item_name if item_name else row[1]
    return {"order_id": str(row[0]), "amount": amount, "pack": pack}


def get_referral_balance(user_id):
    uid = _parse_int(user_id, 0) or 0
    row = None
    try:
        row = _db_query_one(
            "SELECT balance_uah, total_earned_uah, total_withdrawn_uah FROM referral_balances WHERE user_id=?",
            (uid,),
        )
    except Exception:
        row = None
    if not row:
        return {"balance_uah": 0.0, "total_earned_uah": 0.0, "total_withdrawn_uah": 0.0}
    return {
        "balance_uah": round(_parse_float(row[0], 0.0) or 0.0, 2),
        "total_earned_uah": round(_parse_float(row[1], 0.0) or 0.0, 2),
        "total_withdrawn_uah": round(_parse_float(row[2], 0.0) or 0.0, 2),
    }


def _ensure_referral_balance_row(user_id):
    _db_exec(
        "INSERT OR IGNORE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
        (user_id, 0, 0, 0, _now()),
    )


def _credit_referral_balance(user_id, reward_uah):
    _ensure_referral_balance_row(user_id)
    _db_exec(
        "UPDATE referral_balances SET balance_uah=balance_uah+?, total_earned_uah=total_earned_uah+?, updated_at=? WHERE user_id=?",
        (reward_uah, reward_uah, _now(), user_id),
    )
    return get_referral_balance(user_id)


def award_referral_for_paid_order(buyer_id, order_id=None, order_amount=None, item_name=None):
    """Credit the referrer in UAH from order margin after a paid/completed order."""
    buyer_id = _parse_int(buyer_id, 0) or 0
    if buyer_id <= 0:
        return False
    ref = _db_query_one("SELECT referrer_id FROM referrals WHERE referred_id=?", (buyer_id,))
    if not ref:
        return False
    paid = _resolve_paid_order(buyer_id, order_id=order_id, order_amount=order_amount, item_name=item_name)
    if not paid:
        return False
    resolved_order_id = paid["order_id"]
    already = _db_query_one("SELECT order_id FROM referral_earnings WHERE order_id=?", (resolved_order_id,))
    if already:
        _mark_order_referral_processed(resolved_order_id)
        return False
    referrer_id = int(ref[0])
    settings = growth_public_settings()
    amount = _parse_float(paid["amount"], 0.0) or 0.0
    margin_uah, _source = compute_order_margin_uah(amount, paid.get("pack"))
    extra_pct = 0.0
    extra_fn = _ctx.get("vip_referral_extra_pct")
    if extra_fn:
        try:
            extra_pct = float(extra_fn(referrer_id) or 0)
        except Exception:
            extra_pct = 0.0
    raw_reward = round(margin_uah * ((float(settings["referral_margin_pct"]) + extra_pct) / 100.0), 2)
    prior_count_row = _db_query_one(
        "SELECT COUNT(*) FROM referral_earnings WHERE referrer_id=? AND referred_id=?",
        (referrer_id, buyer_id),
    )
    prior_count = int(prior_count_row[0] or 0) if prior_count_row else 0
    prior_sum_row = _db_query_one(
        "SELECT COALESCE(SUM(reward_uah), 0) FROM referral_earnings WHERE referrer_id=? AND referred_id=?",
        (referrer_id, buyer_id),
    )
    prior_sum = _parse_float(prior_sum_row[0], 0.0) or 0.0 if prior_sum_row else 0.0
    reward_uah = raw_reward
    if prior_count >= int(settings["referral_max_orders"]):
        reward_uah = 0.0
    remaining_cap = max(0.0, float(settings["referral_max_uah"]) - prior_sum)
    reward_uah = round(min(max(0.0, reward_uah), remaining_cap), 2)
    owner_net_uah = round(max(0.0, margin_uah - reward_uah), 2)
    try:
        _db_exec(
            "INSERT INTO referral_earnings (order_id, referred_id, referrer_id, order_amount, margin_uah, reward_uah, owner_net_uah, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (resolved_order_id, buyer_id, referrer_id, amount, margin_uah, reward_uah, owner_net_uah, _now()),
        )
    except Exception:
        _mark_order_referral_processed(resolved_order_id)
        return False
    _mark_order_referral_processed(resolved_order_id)
    if reward_uah <= 0:
        return False
    balance = _credit_referral_balance(referrer_id, reward_uah)
    min_withdraw = settings["referral_min_withdraw_uah"]
    _send_plain(
        referrer_id,
        (
            f"💸 Ваш друг оплатив замовлення! Вам нараховано +{reward_uah:.2f} грн "
            f"на реферальний баланс (баланс: {balance['balance_uah']:.2f} грн). "
            f"Вивід на картку від {min_withdraw:g} грн."
        ),
    )
    return True


def process_completed_order_rewards(order_id, user_id, amount):
    """Safe post-completion hook. Does not touch payment verification."""
    pack = None
    try:
        row = _db_query_one("SELECT pack, amount FROM orders WHERE id=?", (order_id,))
        if row:
            pack = row[0]
            if amount in (None, "", 0, "0"):
                amount = row[1]
    except Exception:
        pack = None
    awarded_ref = award_referral_for_paid_order(
        user_id, order_id=order_id, order_amount=amount, item_name=pack
    )
    awarded_cart = maybe_award_cart_upsell(order_id, user_id, amount)
    hook = _ctx.get("on_order_completed")
    if hook:
        try:
            hook(order_id, user_id, amount, pack)
        except Exception as exc:
            logging.warning(f"on_order_completed hook failed: {exc}")
    return {"referral": awarded_ref, "cart_bonus": awarded_cart}


def scan_completed_orders_for_rewards(limit=50):
    """Catch completions that did not go through admin mark-paid (without editing FazerCards)."""
    try:
        rows = _db_query(
            "SELECT id, chat_id, amount, pack FROM orders WHERE status='done' ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        )
    except Exception:
        return 0
    processed = 0
    for order_id, chat_id, amount, pack in rows:
        existing = _db_query_one(
            "SELECT cart_bonus_awarded, referral_awarded FROM order_growth_rewards WHERE order_id=?",
            (order_id,),
        )
        if existing and existing[0] and existing[1]:
            continue
        process_completed_order_rewards(order_id, chat_id, amount)
        processed += 1
    return processed


def list_referral_withdrawals(user_id, limit=10):
    uid = _parse_int(user_id, 0) or 0
    try:
        rows = _db_query(
            "SELECT id, amount_uah, card_number, status, created_at, processed_at FROM referral_withdrawals WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (uid, int(limit)),
        )
    except Exception:
        return []
    items = []
    for row in rows or []:
        digits = normalize_card_number(row[2])
        items.append({
            "id": row[0],
            "amount_uah": round(_parse_float(row[1], 0.0) or 0.0, 2),
            "card_number": format_card_number(digits) if digits else "",
            "status": row[3] or "pending",
            "created_at": (row[4] or "")[:16],
            "processed_at": (row[5] or "")[:16],
        })
    return items


def get_referral_stats(user_id):
    uid = _parse_int(user_id, 0) or 0
    settings = growth_public_settings()
    invited = 0
    try:
        row = _db_query_one("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (uid,))
        invited = int(row[0] or 0) if row else 0
    except Exception:
        invited = 0
    balance = get_referral_balance(uid)
    return {
        "ok": True,
        "invited": invited,
        "invited_count": invited,
        "balance_uah": balance["balance_uah"],
        "total_earned_uah": balance["total_earned_uah"],
        "total_withdrawn_uah": balance["total_withdrawn_uah"],
        "min_withdraw_uah": settings["referral_min_withdraw_uah"],
        "margin_pct": settings["referral_margin_pct"],
        "max_orders": settings["referral_max_orders"],
        "max_uah": settings["referral_max_uah"],
        "fallback_margin_pct": settings["referral_fallback_margin_pct"],
        "withdrawals": list_referral_withdrawals(uid),
        "can_withdraw": balance["balance_uah"] + 1e-9 >= float(settings["referral_min_withdraw_uah"]),
    }


def referral_rules_text(settings=None):
    settings = settings or growth_public_settings()
    return (
        f"Запроси друга за своїм посиланням. З перших {int(settings['referral_max_orders'])} "
        f"оплачених замовлень друга ти отримуєш {settings['referral_margin_pct']:g}% від маржі в гривнях "
        f"(до {settings['referral_max_uah']:g} грн з одного друга). "
        f"Вивід на картку від {settings['referral_min_withdraw_uah']:g} грн."
    )


def referral_withdraw_cancel_markup():
    return {"inline_keyboard": [[{"text": "❌ Скасувати", "callback_data": "ref_withdraw_cancel"}]]}


def referral_withdraw_admin_markup(withdraw_id):
    return {"inline_keyboard": [[
        {"text": "✅ Виплачено", "callback_data": f"ref_withdraw_paid_{withdraw_id}"},
        {"text": "❌ Відхилити", "callback_data": f"ref_withdraw_reject_{withdraw_id}"},
    ]]}


def start_referral_withdraw(user_id):
    uid = _parse_int(user_id, 0) or 0
    stats = get_referral_stats(uid)
    if not stats.get("can_withdraw"):
        min_withdraw = stats["min_withdraw_uah"]
        return {
            "ok": False,
            "error": f"Мінімальний вивід від {min_withdraw:g} грн. Зараз на балансі {stats['balance_uah']:.2f} грн.",
        }
    pending = _db_query_one(
        "SELECT id FROM referral_withdrawals WHERE user_id=? AND status='pending' LIMIT 1",
        (uid,),
    )
    if pending:
        return {"ok": False, "error": "У вас уже є заявка на вивід, яка очікує виплати"}
    _db_exec(
        "INSERT OR REPLACE INTO referral_withdraw_awaiting (user_id, created_at) VALUES (?,?)",
        (uid, _now()),
    )
    prompt = (
        f"💸 Вивід {stats['balance_uah']:.2f} грн на картку\n\n"
        "Надішли в чат лише 16-значний номер картки.\n"
        "Не надсилай CVV і термін дії — лише номер картки.\n\n"
        "Якщо передумав, натисни «❌ Скасувати»."
    )
    send_telegram_message(uid, prompt, reply_markup=referral_withdraw_cancel_markup())
    return {"ok": True, "message": prompt, "balance_uah": stats["balance_uah"]}


def cancel_referral_withdraw(user_id):
    uid = _parse_int(user_id, 0) or 0
    _db_exec("DELETE FROM referral_withdraw_awaiting WHERE user_id=?", (uid,))
    send_telegram_message(uid, "❌ Заявку на вивід скасовано.")
    return {"ok": True}


def get_referral_withdraw_awaiting(user_id):
    uid = _parse_int(user_id, 0) or 0
    try:
        row = _db_query_one("SELECT user_id FROM referral_withdraw_awaiting WHERE user_id=?", (uid,))
    except Exception:
        return None
    return uid if row else None


def _lookup_username(user_id):
    try:
        row = _db_query_one("SELECT user FROM orders WHERE chat_id=? AND user IS NOT NULL AND user != '' ORDER BY created_at DESC LIMIT 1", (user_id,))
        if row and row[0]:
            return str(row[0]).lstrip("@")
    except Exception:
        pass
    return ""


def request_referral_withdraw(user_id, card_number, amount_uah=None, username=""):
    uid = _parse_int(user_id, 0) or 0
    if uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    ok, digits, error = validate_card_number(card_number)
    if not ok:
        return {"ok": False, "error": error}
    settings = growth_public_settings()
    min_withdraw = float(settings["referral_min_withdraw_uah"])
    with _referral_lock:
        pending = _db_query_one(
            "SELECT id FROM referral_withdrawals WHERE user_id=? AND status='pending' LIMIT 1",
            (uid,),
        )
        if pending:
            return {"ok": False, "error": "У вас уже є заявка на вивід, яка очікує виплати"}
        _ensure_referral_balance_row(uid)
        balance = get_referral_balance(uid)["balance_uah"]
        if balance + 1e-9 < min_withdraw:
            return {"ok": False, "error": f"Мінімальний вивід від {min_withdraw:g} грн"}
        requested = _parse_float(amount_uah, None)
        if requested is None:
            withdraw_amount = round(balance, 2)
        else:
            withdraw_amount = round(requested, 2)
            if withdraw_amount + 1e-9 < min_withdraw:
                return {"ok": False, "error": f"Мінімальний вивід від {min_withdraw:g} грн"}
            if withdraw_amount - 1e-9 > balance:
                return {"ok": False, "error": "Недостатньо коштів на реферальному балансі"}
        cur = _db_exec(
            "UPDATE referral_balances SET balance_uah=balance_uah-?, updated_at=? WHERE user_id=? AND balance_uah>=?",
            (withdraw_amount, _now(), uid, withdraw_amount),
        )
        if _cursor_rowcount(cur) <= 0:
            return {"ok": False, "error": "Недостатньо коштів на реферальному балансі"}
        cur = _db_exec(
            "INSERT INTO referral_withdrawals (user_id, amount_uah, card_number, status, created_at, processed_at, admin_id) VALUES (?,?,?,?,?,?,?)",
            (uid, withdraw_amount, digits, "pending", _now(), "", 0),
        )
        withdraw_id = _cursor_lastrowid(cur)
        if not withdraw_id:
            row = _db_query_one(
                "SELECT id FROM referral_withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 1",
                (uid,),
            )
            withdraw_id = int(row[0]) if row else 0
        _db_exec("DELETE FROM referral_withdraw_awaiting WHERE user_id=?", (uid,))
    uname = (username or _lookup_username(uid) or "").lstrip("@")
    user_label = f"@{uname}" if uname else str(uid)
    admin_text = (
        f"💸 ЗАЯВКА НА ВИВІД РЕФЕРАЛЬНИХ\n"
        f"🆔 #{withdraw_id}\n"
        f"👤 {_html_escape(user_label)} (ID: {uid})\n"
        f"💵 {withdraw_amount:.2f} грн\n"
        f"💳 Картка:\n<code>{format_card_number(digits)}</code>"
    )
    markup = referral_withdraw_admin_markup(withdraw_id)
    for admin_id in _admin_recipient_ids():
        send_telegram_message(admin_id, admin_text, reply_markup=markup, parse_mode="HTML")
    send_telegram_message(
        uid,
        f"✅ Заявку на вивід #{withdraw_id} на {withdraw_amount:.2f} грн надіслано. Очікуй виплату на картку.",
    )
    return {
        "ok": True,
        "id": withdraw_id,
        "amount_uah": withdraw_amount,
        "balance_uah": get_referral_balance(uid)["balance_uah"],
        "status": "pending",
    }


def submit_referral_withdraw_card(user_id, card_text, username=""):
    uid = _parse_int(user_id, 0) or 0
    if not get_referral_withdraw_awaiting(uid):
        return {"ok": False, "error": "Немає активного запиту на вивід"}
    ok, _digits, error = validate_card_number(card_text)
    if not ok:
        send_telegram_message(
            uid,
            f"❌ {error}\n"
            "Спробуй ще раз або натисни «❌ Скасувати».",
            reply_markup=referral_withdraw_cancel_markup(),
        )
        return {"ok": False, "error": error, "retry": True}
    return request_referral_withdraw(uid, card_text, username=username)


def _get_withdrawal(withdraw_id):
    wid = _parse_int(withdraw_id, 0) or 0
    if wid <= 0:
        return None
    return _db_query_one(
        "SELECT id, user_id, amount_uah, card_number, status FROM referral_withdrawals WHERE id=?",
        (wid,),
    )


def complete_referral_withdraw(admin_id, withdraw_id):
    if not _caller_is_admin(admin_id):
        return {"ok": False, "error": "Тільки для адміна", "forbidden": True}
    row = _get_withdrawal(withdraw_id)
    if not row:
        return {"ok": False, "error": "Заявку не знайдено"}
    wid, user_id, amount, _card, status = row
    amount = round(_parse_float(amount, 0.0) or 0.0, 2)
    if status == "paid":
        return {"ok": True, "already": True, "message": f"✅ Вивід #{wid} уже виплачено"}
    if status != "pending":
        return {"ok": False, "error": "Заявку вже оброблено"}
    with _referral_lock:
        fresh = _get_withdrawal(wid)
        if not fresh or fresh[4] != "pending":
            return {"ok": False, "error": "Заявку вже оброблено"}
        _db_exec(
            "UPDATE referral_withdrawals SET status='paid', processed_at=?, admin_id=? WHERE id=? AND status='pending'",
            (_now(), int(admin_id or 0), wid),
        )
        _ensure_referral_balance_row(user_id)
        _db_exec(
            "UPDATE referral_balances SET total_withdrawn_uah=total_withdrawn_uah+?, updated_at=? WHERE user_id=?",
            (amount, _now(), user_id),
        )
    send_telegram_message(user_id, f"✅ Виплату {amount:.2f} грн відправлено на вашу картку!")
    return {"ok": True, "already": False, "message": f"✅ Вивід #{wid} позначено як виплачений", "id": wid}


def reject_referral_withdraw(admin_id, withdraw_id):
    if not _caller_is_admin(admin_id):
        return {"ok": False, "error": "Тільки для адміна", "forbidden": True}
    row = _get_withdrawal(withdraw_id)
    if not row:
        return {"ok": False, "error": "Заявку не знайдено"}
    wid, user_id, amount, _card, status = row
    amount = round(_parse_float(amount, 0.0) or 0.0, 2)
    if status == "rejected":
        return {"ok": True, "already": True, "message": f"❌ Вивід #{wid} уже відхилено"}
    if status != "pending":
        return {"ok": False, "error": "Заявку вже оброблено"}
    with _referral_lock:
        fresh = _get_withdrawal(wid)
        if not fresh or fresh[4] != "pending":
            return {"ok": False, "error": "Заявку вже оброблено"}
        _db_exec(
            "UPDATE referral_withdrawals SET status='rejected', processed_at=?, admin_id=? WHERE id=? AND status='pending'",
            (_now(), int(admin_id or 0), wid),
        )
        _ensure_referral_balance_row(user_id)
        _db_exec(
            "UPDATE referral_balances SET balance_uah=balance_uah+?, updated_at=? WHERE user_id=?",
            (amount, _now(), user_id),
        )
    send_telegram_message(
        user_id,
        f"❌ Заявку на вивід #{wid} відхилено, {amount:.2f} грн повернуто на ваш реферальний баланс.",
    )
    return {"ok": True, "already": False, "message": f"❌ Вивід #{wid} відхилено, кошти повернуто", "id": wid}


def _round_uah(value):
    return round(_parse_float(value, 0.0) or 0.0, 2)


def _lookup_referral_user_identity(user_id):
    """Best-effort username/display name from tables that already store them."""
    uid = _parse_int(user_id, 0) or 0
    lookups = (
        "SELECT user FROM orders WHERE chat_id=? AND user IS NOT NULL AND user!='' LIMIT 1",
        "SELECT username FROM tickets WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
        "SELECT username FROM pending_wheel_spins WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
        "SELECT username FROM donations WHERE user_id=? AND username IS NOT NULL AND username!='' LIMIT 1",
    )
    for sql in lookups:
        try:
            row = _db_query_one(sql, (uid,))
        except Exception:
            continue
        if row and row[0]:
            name = str(row[0]).strip().lstrip("@")
            if name:
                return {"username": name, "display_name": name}
    return {"username": "", "display_name": ""}


def _collect_referral_admin_user_ids():
    user_ids = set()
    queries = (
        "SELECT DISTINCT referrer_id FROM referrals WHERE referrer_id IS NOT NULL",
        "SELECT user_id FROM referral_balances WHERE COALESCE(balance_uah, 0) > 0 OR COALESCE(total_earned_uah, 0) > 0 OR COALESCE(total_withdrawn_uah, 0) > 0",
    )
    for sql in queries:
        try:
            rows = _db_query(sql)
        except Exception:
            rows = []
        for row in rows or []:
            uid = _parse_int(row[0], 0) or 0
            if uid:
                user_ids.add(uid)
    return user_ids


def _referral_referred_count(user_id):
    try:
        row = _db_query_one("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (user_id,))
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _referral_paid_count(user_id):
    try:
        row = _db_query_one(
            "SELECT COUNT(DISTINCT referred_id) FROM referral_earnings WHERE referrer_id=? AND COALESCE(reward_uah, 0) > 0",
            (user_id,),
        )
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _sql_in_placeholders(count):
    return ",".join(["?"] * int(count))


def _bulk_referral_balances(user_ids):
    balances = {
        uid: {"balance_uah": 0.0, "total_earned_uah": 0.0, "total_withdrawn_uah": 0.0}
        for uid in user_ids
    }
    if not user_ids:
        return balances
    try:
        rows = _db_query(
            "SELECT user_id, balance_uah, total_earned_uah, total_withdrawn_uah FROM referral_balances "
            f"WHERE user_id IN ({_sql_in_placeholders(len(user_ids))})",
            tuple(user_ids),
        )
    except Exception:
        return balances
    for row in rows or []:
        uid = _parse_int(row[0], 0) or 0
        if uid not in balances:
            continue
        balances[uid] = {
            "balance_uah": round(_parse_float(row[1], 0.0) or 0.0, 2),
            "total_earned_uah": round(_parse_float(row[2], 0.0) or 0.0, 2),
            "total_withdrawn_uah": round(_parse_float(row[3], 0.0) or 0.0, 2),
        }
    return balances


def _bulk_referral_counts(user_ids):
    referred = {uid: 0 for uid in user_ids}
    paid = {uid: 0 for uid in user_ids}
    if not user_ids:
        return referred, paid
    params = tuple(user_ids)
    placeholders = _sql_in_placeholders(len(user_ids))
    try:
        rows = _db_query(
            f"SELECT referrer_id, COUNT(*) FROM referrals WHERE referrer_id IN ({placeholders}) GROUP BY referrer_id",
            params,
        )
        for row in rows or []:
            uid = _parse_int(row[0], 0) or 0
            if uid in referred:
                referred[uid] = int(row[1] or 0)
    except Exception:
        pass
    try:
        rows = _db_query(
            "SELECT referrer_id, COUNT(DISTINCT referred_id) FROM referral_earnings "
            f"WHERE referrer_id IN ({placeholders}) AND COALESCE(reward_uah, 0) > 0 GROUP BY referrer_id",
            params,
        )
        for row in rows or []:
            uid = _parse_int(row[0], 0) or 0
            if uid in paid:
                paid[uid] = int(row[1] or 0)
    except Exception:
        pass
    return referred, paid


def _bulk_lookup_referral_identities(user_ids):
    identities = {uid: {"username": "", "display_name": ""} for uid in user_ids}
    if not user_ids:
        return identities
    remaining = set(user_ids)
    params = tuple(user_ids)
    placeholders = _sql_in_placeholders(len(user_ids))
    lookups = (
        f"SELECT chat_id, user FROM orders WHERE chat_id IN ({placeholders}) AND user IS NOT NULL AND user!=''",
        f"SELECT user_id, username FROM tickets WHERE user_id IN ({placeholders}) AND username IS NOT NULL AND username!=''",
        f"SELECT user_id, username FROM pending_wheel_spins WHERE user_id IN ({placeholders}) AND username IS NOT NULL AND username!=''",
        f"SELECT user_id, username FROM donations WHERE user_id IN ({placeholders}) AND username IS NOT NULL AND username!=''",
    )
    for sql in lookups:
        if not remaining:
            break
        try:
            rows = _db_query(sql, params)
        except Exception:
            continue
        for row in rows or []:
            uid = _parse_int(row[0], 0) or 0
            if uid not in remaining:
                continue
            name = str(row[1] or "").strip().lstrip("@")
            if name:
                identities[uid] = {"username": name, "display_name": name}
                remaining.discard(uid)
    return identities


def list_referral_admin_referrers(min_withdraw_uah=None):
    """Users with referrals or any referral money, sorted for the admin reserve view."""
    settings = growth_public_settings()
    min_withdraw = _parse_float(min_withdraw_uah, None)
    if min_withdraw is None:
        min_withdraw = float(settings["referral_min_withdraw_uah"])
    user_ids = sorted(_collect_referral_admin_user_ids())
    balances = _bulk_referral_balances(user_ids)
    identities = _bulk_lookup_referral_identities(user_ids)
    referred_counts, paid_counts = _bulk_referral_counts(user_ids)
    referrers = []
    for uid in user_ids:
        balance = balances.get(uid) or {"balance_uah": 0.0, "total_earned_uah": 0.0, "total_withdrawn_uah": 0.0}
        identity = identities.get(uid) or {"username": "", "display_name": ""}
        balance_uah = _round_uah(balance["balance_uah"])
        referrers.append({
            "user_id": uid,
            "username": identity["username"],
            "display_name": identity["display_name"],
            "referred_count": referred_counts.get(uid, 0),
            "paid_referrals_count": paid_counts.get(uid, 0),
            "balance_uah": balance_uah,
            "total_earned_uah": _round_uah(balance["total_earned_uah"]),
            "total_withdrawn_uah": _round_uah(balance["total_withdrawn_uah"]),
            "ready_to_withdraw": balance_uah + 1e-9 >= float(min_withdraw),
        })
    referrers.sort(key=lambda item: (-item["balance_uah"], -item["referred_count"], item["user_id"]))
    return referrers


def get_referral_reserve_totals(min_withdraw_uah=None):
    settings = growth_public_settings()
    min_withdraw = _parse_float(min_withdraw_uah, None)
    if min_withdraw is None:
        min_withdraw = float(settings["referral_min_withdraw_uah"])
    total_balance = 0.0
    ready_sum = 0.0
    ready_count = 0
    try:
        row = _db_query_one("SELECT COALESCE(SUM(balance_uah), 0) FROM referral_balances")
        total_balance = _round_uah(row[0] if row else 0.0)
    except Exception:
        total_balance = 0.0
    try:
        rows = _db_query("SELECT balance_uah FROM referral_balances")
        for item in rows or []:
            balance_uah = _round_uah(item[0])
            if balance_uah + 1e-9 >= float(min_withdraw):
                ready_sum += balance_uah
                ready_count += 1
    except Exception:
        ready_sum = 0.0
        ready_count = 0
    return {
        "total_balance_uah": total_balance,
        "ready_to_withdraw_uah": round(ready_sum, 2),
        "ready_to_withdraw_count": ready_count,
        "min_withdraw_uah": round(float(min_withdraw), 2),
    }


def get_referral_admin_summary():
    owner_net = 0.0
    referrer_paid = 0.0
    pending_total = 0.0
    try:
        row = _db_query_one("SELECT COALESCE(SUM(owner_net_uah), 0), COALESCE(SUM(reward_uah), 0) FROM referral_earnings")
        if row:
            owner_net = round(_parse_float(row[0], 0.0) or 0.0, 2)
            referrer_paid = round(_parse_float(row[1], 0.0) or 0.0, 2)
    except Exception:
        pass
    pending = []
    try:
        rows = _db_query(
            "SELECT id, user_id, amount_uah, card_number, created_at FROM referral_withdrawals WHERE status='pending' ORDER BY id DESC LIMIT 50"
        )
        for item in rows or []:
            digits = normalize_card_number(item[3])
            pending.append({
                "id": item[0],
                "user_id": item[1],
                "amount_uah": round(_parse_float(item[2], 0.0) or 0.0, 2),
                "card_number": format_card_number(digits) if digits else "",
                "created_at": (item[4] or "")[:16],
            })
            pending_total += _parse_float(item[2], 0.0) or 0.0
    except Exception:
        pending = []
    withdrawn = 0.0
    try:
        row = _db_query_one("SELECT COALESCE(SUM(total_withdrawn_uah), 0) FROM referral_balances")
        withdrawn = round(_parse_float(row[0], 0.0) or 0.0, 2) if row else 0.0
    except Exception:
        withdrawn = 0.0
    settings = growth_public_settings()
    min_withdraw = float(settings["referral_min_withdraw_uah"])
    reserve = get_referral_reserve_totals(min_withdraw)
    referrers = list_referral_admin_referrers(min_withdraw)
    return {
        "ok": True,
        "owner_net_uah": owner_net,
        "referrer_reward_uah": referrer_paid,
        "total_withdrawn_uah": withdrawn,
        "pending_withdraw_uah": round(pending_total, 2),
        "pending_count": len(pending),
        "pending": pending,
        "total_balance_uah": reserve["total_balance_uah"],
        "ready_to_withdraw_uah": reserve["ready_to_withdraw_uah"],
        "ready_to_withdraw_count": reserve["ready_to_withdraw_count"],
        "min_withdraw_uah": reserve["min_withdraw_uah"],
        "referrers": referrers,
        "settings": settings,
    }


# ── Abandoned cart reminders ────────────────────────────────────────────────

def _parse_dt(value):
    text = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except Exception:
            continue
    return None


def remind_abandoned_carts(now=None):
    settings = growth_public_settings()
    delay_min = settings["abandoned_cart_delay_min"]
    cooldown_h = settings["abandoned_cart_cooldown_hours"]
    now = now or datetime.now()
    purge_discontinued_cart_gifts()
    try:
        rows = _db_query("SELECT user_id, MIN(added_at), MAX(added_at) FROM cart GROUP BY user_id")
    except Exception as exc:
        logging.warning(f"abandoned cart scan failed: {exc}")
        return {"ok": False, "reminded": 0, "error": str(exc)}
    reminded = 0
    skipped = 0
    markup = shop_button_markup()
    for user_id, first_added, last_added in rows:
        uid = _parse_int(user_id, 0) or 0
        if uid <= 0 or _is_banned(uid):
            skipped += 1
            continue
        try:
            pack_rows = _db_query("SELECT pack FROM cart WHERE user_id=?", (uid,))
        except Exception:
            pack_rows = []
        if not any(is_active_cart_pack(row[0]) for row in (pack_rows or [])):
            skipped += 1
            continue
        added_dt = _parse_dt(first_added) or _parse_dt(last_added)
        if not added_dt:
            skipped += 1
            continue
        age_min = (now - added_dt).total_seconds() / 60.0
        if age_min < delay_min:
            skipped += 1
            continue
        later_order = _db_query_one(
            "SELECT id FROM orders WHERE chat_id=? AND created_at>=? LIMIT 1",
            (uid, first_added or last_added),
        )
        if later_order:
            skipped += 1
            continue
        rem = _db_query_one("SELECT last_reminded_at FROM cart_reminders WHERE user_id=?", (uid,))
        if rem and rem[0]:
            last_dt = _parse_dt(rem[0])
            if last_dt and (now - last_dt) < timedelta(hours=cooldown_h):
                skipped += 1
                continue
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "abandoned_cart")
        except Exception:
            text = (
                "🛒 Ти залишив паки в кошику Nezuko.\n\n"
                "Вони ще чекають — можна оформити замовлення за хвилину, коли буде зручно 🌸"
            )
        ok, _kind, _detail = send_telegram_message(uid, text, attach_shop_button=bool(markup))
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        if rem:
            _db_exec(
                "UPDATE cart_reminders SET last_reminded_at=?, last_cart_at=? WHERE user_id=?",
                (stamp, last_added or first_added, uid),
            )
        else:
            _db_exec(
                "INSERT OR REPLACE INTO cart_reminders (user_id, last_reminded_at, last_cart_at) VALUES (?,?,?)",
                (uid, stamp, last_added or first_added),
            )
        if ok:
            reminded += 1
        time.sleep(0.05)
    return {"ok": True, "reminded": reminded, "skipped": skipped}


def _format_delay_notice(template, order_id):
    text = (template or DEFAULT_ORDER_DELAY_NOTICE).replace("{order_id}", str(order_id))
    return text


def notify_delayed_orders(now=None):
    """Send one reassurance message for pending orders waiting on admin fulfillment."""
    settings = growth_public_settings()
    if not settings.get("order_delay_notice_enabled"):
        return {"ok": True, "sent": 0, "skipped": 0, "disabled": True}
    delay_min = settings.get("order_delay_notice_min") or 5
    template = settings.get("order_delay_notice_text") or DEFAULT_ORDER_DELAY_NOTICE
    now = now or datetime.now()
    placeholders = ",".join(["?"] * len(WAITING_ADMIN_STATUSES))
    try:
        rows = _db_query(
            f"SELECT id, chat_id, status, created_at FROM orders WHERE status IN ({placeholders})",
            WAITING_ADMIN_STATUSES,
        )
    except Exception as exc:
        logging.warning(f"order delay scan failed: {exc}")
        return {"ok": False, "sent": 0, "error": str(exc)}
    sent = 0
    skipped = 0
    for order_id, chat_id, status, created_at in rows:
        uid = _parse_int(chat_id, 0) or 0
        if not order_id or uid <= 0:
            skipped += 1
            continue
        created_dt = _parse_dt(created_at)
        if not created_dt:
            skipped += 1
            continue
        age_min = (now - created_dt).total_seconds() / 60.0
        if age_min < delay_min:
            skipped += 1
            continue
        already = _db_query_one("SELECT order_id FROM order_delay_notices WHERE order_id=?", (order_id,))
        if already:
            skipped += 1
            continue
        try:
            cur = _db_exec(
                "INSERT OR IGNORE INTO order_delay_notices (order_id, user_id, sent_at) VALUES (?,?,?)",
                (str(order_id), uid, now.strftime("%Y-%m-%d %H:%M:%S")),
            )
            if getattr(cur, "rowcount", 1) == 0:
                skipped += 1
                continue
        except Exception:
            skipped += 1
            continue
        if (template or DEFAULT_ORDER_DELAY_NOTICE) == DEFAULT_ORDER_DELAY_NOTICE:
            try:
                import i18n as _i18n
                text = _i18n.tu(uid, "delay_notice", order_id=order_id)
            except Exception:
                text = _format_delay_notice(template, order_id)
        else:
            text = _format_delay_notice(template, order_id)
        ok, _kind, _detail = send_telegram_message(
            uid, text, attach_shop_button=False, reply_markup=refund_request_markup(order_id, uid)
        )
        if ok:
            sent += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent, "skipped": skipped}


def refund_request_markup(order_id, user_id=None):
    label = "💸 Повернути гроші"
    if user_id:
        try:
            import i18n as _i18n
            label = _i18n.tu(user_id, "refund_btn")
        except Exception:
            pass
    return {"inline_keyboard": [[{"text": label, "callback_data": f"refund_req:{order_id}"}]]}


def refund_cancel_markup():
    return {"inline_keyboard": [[{"text": "❌ Скасувати", "callback_data": "refund_cancel"}]]}


def manager_handle():
    raw = (
        os.environ.get("MANAGER_USERNAME")
        or os.environ.get("MANAGER_HANDLE")
        or "Manager_Nezuko"
    )
    handle = str(raw).strip().lstrip("@")
    return handle or "Manager_Nezuko"


def manager_dm_url():
    return f"https://t.me/{manager_handle()}"


def manager_dm_markup():
    return {"inline_keyboard": [[{"text": "💬 Написати менеджеру", "url": manager_dm_url()}]]}


def message_customer(user_id, text, order_id=None):
    uid = _parse_int(user_id, 0) or 0
    body = str(text or "").strip()
    if uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    if not body:
        return {"ok": False, "error": "Текст повідомлення порожній"}
    if len(body) > 3500:
        return {"ok": False, "error": "Текст повідомлення задовгий"}
    order_id = str(order_id or "").strip()
    header = "📩 Повідомлення від менеджера Nezuko UC Shop:"
    if order_id:
        header += f"\nЗамовлення #{order_id}"
    full = f"{header}\n\n{body}"
    ok, kind, detail = send_telegram_message(uid, full, reply_markup=manager_dm_markup())
    if ok:
        return {"ok": True, "user_id": uid, "order_id": order_id or None}
    if kind == "blocked":
        return {"ok": False, "error": "Користувач заблокував бота або чат недоступний", "kind": kind}
    return {"ok": False, "error": f"Не вдалося надіслати повідомлення: {detail or kind}", "kind": kind}


def admin_message_cancel_markup():
    return {"inline_keyboard": [[{"text": "❌ Скасувати", "callback_data": "msg_cancel"}]]}


def start_admin_message_prompt(admin_id, user_id, order_id=None):
    admin_id = _parse_int(admin_id, 0) or 0
    uid = _parse_int(user_id, 0) or 0
    if admin_id <= 0 or uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    _admin_msg_awaiting[admin_id] = {"user_id": uid, "order_id": str(order_id or "").strip()}
    order_line = f"\nЗамовлення #{order_id}" if order_id else ""
    prompt = (
        f"💬 Написати клієнту\n"
        f"ID: {uid}{order_line}\n\n"
        "Надішли текст повідомлення одним повідомленням.\n"
        "Клієнт отримає його від бота з кнопкою «💬 Написати менеджеру»."
    )
    send_telegram_message(admin_id, prompt, reply_markup=admin_message_cancel_markup())
    return {"ok": True, "user_id": uid, "order_id": order_id or None}


def get_admin_message_awaiting(admin_id):
    return _admin_msg_awaiting.get(_parse_int(admin_id, 0) or 0)


def cancel_admin_message(admin_id):
    _admin_msg_awaiting.pop(_parse_int(admin_id, 0) or 0, None)
    send_telegram_message(admin_id, "❌ Надсилання клієнту скасовано.")
    return {"ok": True}


def submit_admin_message(admin_id, text):
    pending = get_admin_message_awaiting(admin_id)
    if not pending:
        return {"ok": False, "error": "Немає активного повідомлення клієнту"}
    result = message_customer(pending.get("user_id"), text, pending.get("order_id"))
    if result.get("ok"):
        _admin_msg_awaiting.pop(_parse_int(admin_id, 0) or 0, None)
        send_telegram_message(admin_id, f"✅ Повідомлення надіслано клієнту {pending.get('user_id')}.")
    else:
        send_telegram_message(admin_id, f"❌ {result.get('error') or 'Не вдалося надіслати'}")
    return result


def refund_admin_markup(order_id, user_id=None):
    rows = [[
        {"text": "✅ Повернення зроблено", "callback_data": f"refund_done:{order_id}"},
        {"text": "❌ Відхилити", "callback_data": f"refund_reject:{order_id}"},
    ]]
    uid = _parse_int(user_id, 0) or 0
    if uid > 0:
        rows.append([{"text": "💬 Написати клієнту", "callback_data": f"msg_user:{uid}:{order_id}"}])
    return {"inline_keyboard": rows}


CARD_DIGITS_ERROR = "Номер картки має містити 16 цифр"
CARD_INVALID_ERROR = "Невірний номер картки — перевірте цифри"
_ASCII_DIGITS = frozenset("0123456789")


def normalize_card_number(raw):
    return "".join(ch for ch in str(raw or "") if ch.isdigit())


def _strip_card_separators(raw):
    return str(raw or "").replace(" ", "").replace("-", "")


def _luhn_valid(digits):
    text = str(digits or "")
    if len(text) != 16 or any(ch not in _ASCII_DIGITS for ch in text):
        return False
    total = 0
    for index, ch in enumerate(reversed(text)):
        value = ord(ch) - 48
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def validate_card_number(raw):
    cleaned = _strip_card_separators(raw)
    if len(cleaned) != 16 or any(ch not in _ASCII_DIGITS for ch in cleaned):
        return False, cleaned, CARD_DIGITS_ERROR
    if len(set(cleaned)) == 1 or not _luhn_valid(cleaned):
        return False, cleaned, CARD_INVALID_ERROR
    return True, cleaned, ""


def format_card_number(digits):
    digits = normalize_card_number(digits)
    return " ".join(digits[i:i + 4] for i in range(0, len(digits), 4))


def _order_row(order_id):
    return _db_query_one(
        "SELECT id, chat_id, pack, status, amount, user FROM orders WHERE id=?",
        (order_id,),
    )


def start_refund_request(user_id, order_id):
    uid = _parse_int(user_id, 0) or 0
    order_id = str(order_id or "").strip()
    if uid <= 0 or not order_id:
        return {"ok": False, "error": "Невірні дані замовлення"}
    row = _order_row(order_id)
    if not row:
        return {"ok": False, "error": "Замовлення не знайдено"}
    _oid, chat_id, pack, status, amount, username = row
    if int(chat_id or 0) != uid:
        return {"ok": False, "error": "Це замовлення належить іншому користувачу"}
    if status != "pending":
        return {"ok": False, "error": "Повернення доступне лише для замовлень, які ще очікують видачі"}
    existing = _db_query_one("SELECT status FROM refund_requests WHERE order_id=?", (order_id,))
    if existing and existing[0] in ("pending", "done"):
        return {"ok": False, "error": "Запит на повернення вже надіслано"}
    _db_exec(
        "INSERT OR REPLACE INTO refund_awaiting (user_id, order_id, created_at) VALUES (?,?,?)",
        (uid, order_id, _now()),
    )
    prompt = (
        f"💸 Повернення за замовлення #{order_id}\n\n"
        "Надішли в чат лише 16-значний номер картки, на яку потрібно повернути гроші.\n"
        "Не надсилай CVV і термін дії — лише номер картки.\n\n"
        "Якщо передумав, натисни «❌ Скасувати»."
    )
    send_telegram_message(uid, prompt, reply_markup=refund_cancel_markup())
    return {"ok": True, "order_id": order_id, "pack": pack, "amount": amount, "message": prompt}


def cancel_refund_request(user_id):
    uid = _parse_int(user_id, 0) or 0
    _db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (uid,))
    send_telegram_message(uid, "❌ Запит на повернення скасовано. Замовлення лишається в роботі 🌸")
    return {"ok": True}


def get_refund_awaiting(user_id):
    uid = _parse_int(user_id, 0) or 0
    row = _db_query_one("SELECT order_id FROM refund_awaiting WHERE user_id=?", (uid,))
    return row[0] if row else None


def _admin_recipient_ids():
    ids = set()
    owner = _owner_id()
    if owner:
        ids.add(owner)
    try:
        for row in _db_query("SELECT id FROM admins"):
            aid = _parse_int(row[0], 0) or 0
            if aid:
                ids.add(aid)
    except Exception:
        pass
    return ids


def submit_refund_card(user_id, card_text, username=""):
    uid = _parse_int(user_id, 0) or 0
    order_id = get_refund_awaiting(uid)
    if not order_id:
        return {"ok": False, "error": "Немає активного запиту на повернення"}
    ok, digits, error = validate_card_number(card_text)
    if not ok:
        send_telegram_message(
            uid,
            f"❌ {error}\n"
            "Спробуй ще раз або натисни «❌ Скасувати».",
            reply_markup=refund_cancel_markup(),
        )
        return {"ok": False, "error": error, "retry": True}
    row = _order_row(order_id)
    if not row or row[3] != "pending" or int(row[1] or 0) != uid:
        _db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (uid,))
        return {"ok": False, "error": "Замовлення вже не очікує видачі"}
    _oid, chat_id, pack, status, amount, order_user = row
    uname = (username or order_user or "").lstrip("@")
    existing = _db_query_one("SELECT status FROM refund_requests WHERE order_id=?", (order_id,))
    if existing and existing[0] == "done":
        _db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (uid,))
        return {"ok": False, "error": "Повернення вже виконано"}
    _db_exec(
        "INSERT OR REPLACE INTO refund_requests (order_id, user_id, username, card_number, status, created_at, resolved_at, resolved_by) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (order_id, uid, uname, digits, "pending", _now(), "", 0),
    )
    _db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (uid,))
    send_telegram_message(uid, f"✅ Запит на повернення за замовлення #{order_id} надіслано адміну. Очікуй підтвердження 🌸")
    user_label = f"@{uname}" if uname else str(uid)
    admin_text = (
        f"💸 ЗАПИТ НА ПОВЕРНЕННЯ\n"
        f"🆔 #{order_id}\n"
        f"📦 {pack}\n"
        f"💵 {amount} грн\n"
        f"👤 {user_label} (ID: {uid})\n"
        f"💳 Картка:\n<code>{format_card_number(digits)}</code>"
    )
    markup = refund_admin_markup(order_id, uid)
    for admin_id in _admin_recipient_ids():
        send_telegram_message(admin_id, admin_text, reply_markup=markup, parse_mode="HTML")
    return {"ok": True, "order_id": order_id, "card_number": digits}


def _caller_is_admin(admin_id):
    fn = _ctx.get("is_admin")
    if fn:
        return bool(fn(admin_id))
    if int(admin_id or 0) == _owner_id():
        return True
    row = _db_query_one("SELECT id FROM admins WHERE id=?", (admin_id,))
    return bool(row)


def complete_refund(admin_id, order_id):
    if not _caller_is_admin(admin_id):
        return {"ok": False, "error": "Тільки для адміна", "forbidden": True}
    order_id = str(order_id or "").strip()
    req = _db_query_one(
        "SELECT user_id, status FROM refund_requests WHERE order_id=?",
        (order_id,),
    )
    if not req:
        return {"ok": False, "error": "Запит на повернення не знайдено"}
    user_id, status = req
    if status == "done":
        return {"ok": True, "already": True, "message": "✅ Повернення виконано"}
    if status == "rejected":
        return {"ok": False, "error": "Запит уже відхилено"}
    _db_exec(
        "UPDATE refund_requests SET status='done', resolved_at=?, resolved_by=? WHERE order_id=? AND status='pending'",
        (_now(), int(admin_id or 0), order_id),
    )
    _db_exec("UPDATE orders SET status='refunded' WHERE id=? AND status='pending'", (order_id,))
    send_telegram_message(user_id, f"✅ Повернення коштів за замовлення #{order_id} виконано!")
    return {"ok": True, "already": False, "message": "✅ Повернення виконано"}


def reject_refund(admin_id, order_id):
    if not _caller_is_admin(admin_id):
        return {"ok": False, "error": "Тільки для адміна", "forbidden": True}
    order_id = str(order_id or "").strip()
    req = _db_query_one("SELECT user_id, status FROM refund_requests WHERE order_id=?", (order_id,))
    if not req:
        return {"ok": False, "error": "Запит на повернення не знайдено"}
    user_id, status = req
    if status == "rejected":
        return {"ok": True, "already": True, "message": "❌ Запит на повернення відхилено"}
    if status == "done":
        return {"ok": False, "error": "Повернення вже виконано"}
    _db_exec(
        "UPDATE refund_requests SET status='rejected', resolved_at=?, resolved_by=? WHERE order_id=? AND status='pending'",
        (_now(), int(admin_id or 0), order_id),
    )
    send_telegram_message(user_id, f"❌ Запит на повернення за замовлення #{order_id} відхилено. Якщо є питання — напиши в підтримку.")
    return {"ok": True, "already": False, "message": "❌ Запит на повернення відхилено"}


REVIEW_REMINDER_MAX_AGE_HOURS = 24


def review_reminder_markup(order_id, user_id=None):
    stars = [{"text": f"{n}⭐", "callback_data": f"rev_star:{order_id}:{n}"} for n in range(1, 6)]
    dismiss = "🔕 Не нагадувати"
    write = "✍️ Написати відгук"
    if user_id:
        try:
            import i18n as _i18n
            dismiss = _i18n.tu(user_id, "review_dismiss")
            write = _i18n.tu(user_id, "write_review")
        except Exception:
            pass
    return {"inline_keyboard": [
        stars[:3],
        stars[3:],
        [{"text": write, "callback_data": f"rev_comment:{order_id}"}],
        [{"text": dismiss, "callback_data": f"rev_dismiss:{order_id}"}],
    ]}


def order_has_review(order_id):
    order_id = str(order_id or "").strip()
    if not order_id:
        return False
    try:
        row = _db_query_one("SELECT 1 FROM reviews WHERE order_id=? LIMIT 1", (order_id,))
        return bool(row)
    except Exception:
        return False


def dismiss_review_reminder(user_id, order_id):
    uid = _parse_int(user_id, 0) or 0
    order_id = str(order_id or "").strip()
    row = _db_query_one("SELECT chat_id FROM orders WHERE id=?", (order_id,))
    if not row or int(row[0] or 0) != uid:
        return {"ok": False, "error": "Замовлення не знайдено"}
    existing = _db_query_one("SELECT order_id FROM review_reminders WHERE order_id=?", (order_id,))
    if existing:
        _db_exec("UPDATE review_reminders SET dismissed=1 WHERE order_id=?", (order_id,))
    else:
        _db_exec(
            "INSERT OR REPLACE INTO review_reminders (order_id, user_id, reminders_sent, last_sent_at, dismissed) VALUES (?,?,?,?,?)",
            (order_id, uid, 0, "", 1),
        )
    try:
        import i18n as _i18n
        send_telegram_message(uid, _i18n.tu(uid, "review_dismissed"))
    except Exception:
        send_telegram_message(uid, "🔕 Добре, більше не нагадуватимемо про відгук за це замовлення.")
    return {"ok": True}


def start_order_review(user_id, order_id, rating=None):
    uid = _parse_int(user_id, 0) or 0
    order_id = str(order_id or "").strip()
    row = _db_query_one("SELECT chat_id, status FROM orders WHERE id=?", (order_id,))
    if not row or int(row[0] or 0) != uid:
        return {"ok": False, "error": "Замовлення не знайдено"}
    if row[1] != "done":
        return {"ok": False, "error": "Відгук можна залишити після виконання замовлення"}
    if order_has_review(order_id):
        return {"ok": False, "error": "Відгук за це замовлення вже збережено"}
    stars = _parse_int(rating, 0) or 0
    if stars and (stars < 1 or stars > 5):
        return {"ok": False, "error": "Оцінка має бути від 1 до 5"}
    _db_exec(
        "INSERT OR REPLACE INTO review_pending (user_id, order_id, rating, created_at) VALUES (?,?,?,?)",
        (uid, order_id, stars or None, _now()),
    )
    if stars:
        prompt = f"⭐ Дякуємо за оцінку {stars}/5 для замовлення #{order_id}!\nНапиши короткий коментар одним повідомленням."
    else:
        prompt = f"✍️ Напиши короткий відгук про замовлення #{order_id}."
    send_telegram_message(uid, prompt)
    return {"ok": True, "order_id": order_id, "rating": stars or None}


def get_review_pending(user_id):
    uid = _parse_int(user_id, 0) or 0
    try:
        row = _db_query_one("SELECT order_id, rating FROM review_pending WHERE user_id=?", (uid,))
    except Exception:
        return None
    if not row:
        return None
    return {"order_id": row[0], "rating": row[1]}


def save_order_review(user_id, text, username=""):
    pending = get_review_pending(user_id)
    if not pending:
        return {"ok": False, "error": "Немає активного відгуку"}
    body = str(text or "").strip()
    if len(body) < 3:
        send_telegram_message(user_id, "❌ Відгук занадто короткий. Напиши хоча б кілька слів.")
        return {"ok": False, "error": "too_short", "retry": True}
    if len(body) > 500:
        send_telegram_message(user_id, "❌ Відгук занадто довгий (макс. 500 символів).")
        return {"ok": False, "error": "too_long", "retry": True}
    order_id = pending["order_id"]
    rating = pending.get("rating")
    if order_has_review(order_id):
        _db_exec("DELETE FROM review_pending WHERE user_id=?", (user_id,))
        return {"ok": False, "error": "Відгук уже збережено"}
    label = f"@{username}" if username else str(user_id)
    stars = f"{'⭐' * int(rating)} " if rating else ""
    stored = f"{stars}{body} (#{order_id})"
    try:
        _db_exec(
            "INSERT INTO reviews (user, text, order_id, rating, user_id) VALUES (?,?,?,?,?)",
            (label, stored, order_id, rating, user_id),
        )
    except Exception:
        _db_exec("INSERT INTO reviews (user, text) VALUES (?,?)", (label, stored))
    _db_exec("DELETE FROM review_pending WHERE user_id=?", (user_id,))
    send_telegram_message(user_id, "✅ Відгук збережено. Дякуємо 🌸")
    return {"ok": True, "order_id": order_id, "rating": rating}


def send_review_reminders(now=None):
    settings = growth_public_settings()
    if not settings.get("review_reminder_enabled"):
        return {"ok": True, "sent": 0, "skipped": 0, "disabled": True}
    interval = settings.get("review_reminder_interval_min") or 30
    max_count = settings.get("review_reminder_max_count") or 2
    now = now or datetime.now()
    try:
        rows = _db_query(
            "SELECT id, chat_id, completed_at, created_at FROM orders WHERE status='done'"
        )
    except Exception as exc:
        logging.warning(f"review reminder scan failed: {exc}")
        return {"ok": False, "sent": 0, "error": str(exc)}
    sent = 0
    skipped = 0
    for order_id, chat_id, completed_at, created_at in rows:
        uid = _parse_int(chat_id, 0) or 0
        stamp = completed_at or created_at
        done_dt = _parse_dt(stamp)
        if uid <= 0 or not order_id or not done_dt:
            skipped += 1
            continue
        age_min = (now - done_dt).total_seconds() / 60.0
        if age_min > REVIEW_REMINDER_MAX_AGE_HOURS * 60:
            skipped += 1
            continue
        if order_has_review(order_id):
            skipped += 1
            continue
        rem = _db_query_one(
            "SELECT reminders_sent, last_sent_at, dismissed FROM review_reminders WHERE order_id=?",
            (order_id,),
        )
        sent_count = int(rem[0] or 0) if rem else 0
        dismissed = bool(rem[2]) if rem else False
        if dismissed or sent_count >= max_count:
            skipped += 1
            continue
        next_n = sent_count + 1
        due_after = interval * next_n
        if age_min < due_after:
            skipped += 1
            continue
        if rem and rem[1]:
            last_dt = _parse_dt(rem[1])
            if last_dt and (now - last_dt).total_seconds() / 60.0 < interval:
                skipped += 1
                continue
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "review_reminder", order_id=order_id)
        except Exception:
            text = (
                f"🌸 Замовлення #{order_id} виконано!\n\n"
                "Будь ласка, оціни сервіс зірками і залиш короткий коментар — це дуже допомагає магазину."
            )
        ok, _kind, _detail = send_telegram_message(uid, text, reply_markup=review_reminder_markup(order_id, uid))
        stamp_now = now.strftime("%Y-%m-%d %H:%M:%S")
        if rem:
            _db_exec(
                "UPDATE review_reminders SET reminders_sent=?, last_sent_at=?, user_id=? WHERE order_id=?",
                (next_n, stamp_now, uid, order_id),
            )
        else:
            _db_exec(
                "INSERT OR REPLACE INTO review_reminders (order_id, user_id, reminders_sent, last_sent_at, dismissed) VALUES (?,?,?,?,?)",
                (order_id, uid, next_n, stamp_now, 0),
            )
        if ok:
            sent += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent, "skipped": skipped}


SAVED_PLAYER_CAP = 5
GIFT_NOTE_MAX = 120
NEW_RP_PACK_KEY = "new_rp"
DEFAULT_NEW_RP_MESSAGE = (
    "👑 Новий Royal Pass уже в PUBG Mobile!\n\n"
    "Ти просив нагадати — сезон уже стартував. UC можна швидко купити в Mini App Nezuko 🌸"
)
LIVE_FEED_ALLOWED_KEYS = ("kind", "pack", "created_at", "relative", "rating")


def valid_saved_player_id(pid):
    return bool(re.fullmatch(r"\d{5,16}", str(pid or "").strip()))


def public_pack_label(pack):
    text = str(pack or "").strip()
    text = re.sub(r"\s*-\s*\d+\s*грн\s*$", "", text).strip()
    return text or "UC"


def uc_amount_from_pack(pack):
    text = str(pack or "")
    if "Набір Підйом" in text or "Prime" in text:
        return 0
    mix_total = re.search(r"\((\d+)\s*UC\)", text)
    if mix_total and ("Мікс" in text or "микс" in text.lower()):
        return int(mix_total.group(1))
    match = re.search(r"(\d+)\s*UC", text)
    return int(match.group(1)) if match else 0


def relative_time_uk(stamp, now=None):
    dt = _parse_dt(stamp)
    if not dt:
        return ""
    now = now or datetime.now()
    sec = max(0, int((now - dt).total_seconds()))
    if sec < 60:
        return "щойно"
    if sec < 3600:
        return f"{sec // 60} хв тому"
    if sec < 86400:
        return f"{sec // 3600} год тому"
    return f"{sec // 86400} дн тому"


def live_pack_prices():
    bulk_fn = _ctx.get("get_all_effective_prices")
    if bulk_fn:
        try:
            prices = bulk_fn() or {}
            if prices:
                return {pack: float(price or 0) for pack, price in prices.items()}
        except Exception as exc:
            logging.warning(f"bulk live pack prices failed: {exc}")
    packs = _ctx.get("all_packs") or {}
    price_fn = _ctx.get("get_effective_price")
    out = {}
    for pack, base in packs.items():
        try:
            price = price_fn(pack) if price_fn else base
            out[pack] = float(price or 0)
        except Exception:
            out[pack] = float(base or 0)
    return out


def uc_catalog_packs(prices=None):
    prices = prices if prices is not None else live_pack_prices()
    items = []
    for pack, price in prices.items():
        uc = uc_amount_from_pack(pack)
        if uc <= 0:
            continue
        items.append({"pack": pack, "uc": uc, "price": int(round(float(price or 0)))})
    items.sort(key=lambda row: (row["uc"], row["price"], row["pack"]))
    return items


def solve_uc_bundle(target_uc, packs=None):
    """Cheapest unbounded combination of UC packs covering target_uc."""
    target = _parse_int(target_uc, 0) or 0
    catalog = packs if packs is not None else uc_catalog_packs()
    usable = []
    for item in catalog or []:
        uc = _parse_int(item.get("uc"), 0) or 0
        price = _parse_int(item.get("price"), 0) or 0
        pack = str(item.get("pack") or "")
        if uc > 0 and price > 0 and pack:
            usable.append({"pack": pack, "uc": uc, "price": price})
    if target <= 0 or not usable:
        return {"ok": False, "error": "Невірна кількість UC", "packs": [], "total_uc": 0, "total_price": 0}
    max_uc = max(row["uc"] for row in usable)
    limit = target + max_uc
    inf = 10 ** 12
    best_cost = [inf] * (limit + 1)
    best_count = [inf] * (limit + 1)
    prev = [None] * (limit + 1)
    best_cost[0] = 0
    best_count[0] = 0
    for amount in range(limit + 1):
        if best_cost[amount] >= inf:
            continue
        for item in usable:
            nxt = amount + item["uc"]
            if nxt > limit:
                continue
            cost = best_cost[amount] + item["price"]
            count = best_count[amount] + 1
            better = cost < best_cost[nxt] or (cost == best_cost[nxt] and count < best_count[nxt])
            if better:
                best_cost[nxt] = cost
                best_count[nxt] = count
                prev[nxt] = (amount, item)
    chosen = None
    for amount in range(target, limit + 1):
        if best_cost[amount] >= inf:
            continue
        key = (best_cost[amount], best_count[amount], amount - target, amount)
        if chosen is None or key < chosen[0]:
            chosen = (key, amount)
    if not chosen:
        return {"ok": False, "error": "Немає підходящого набору", "packs": [], "total_uc": 0, "total_price": 0}
    amount = chosen[1]
    combo = []
    cursor = amount
    while cursor > 0 and prev[cursor]:
        prev_amount, item = prev[cursor]
        combo.append(dict(item))
        cursor = prev_amount
    combo.reverse()
    counts = {}
    ordered = []
    for item in combo:
        pack = item["pack"]
        if pack not in counts:
            ordered.append(pack)
            counts[pack] = 0
        counts[pack] += 1
    breakdown = " + ".join(
        f"{uc_amount_from_pack(pack)} UC" + (f" ×{counts[pack]}" if counts[pack] > 1 else "")
        for pack in ordered
    )
    total_price = int(best_cost[amount])
    return {
        "ok": True,
        "target_uc": target,
        "total_uc": amount,
        "total_price": total_price,
        "packs": combo,
        "pack_keys": [item["pack"] for item in combo],
        "counts": counts,
        "breakdown": f"{breakdown} = {amount} UC · {total_price} грн",
    }


def list_saved_players(user_id):
    uid = _parse_int(user_id, 0) or 0
    try:
        rows = _db_query(
            "SELECT id, player_id, label, last_used_at, created_at FROM saved_player_ids "
            "WHERE user_id=? ORDER BY last_used_at DESC, id DESC",
            (uid,),
        )
    except Exception:
        rows = []
    players = [
        {
            "id": row[0],
            "player_id": row[1] or "",
            "label": row[2] or "",
            "last_used_at": (row[3] or "")[:16],
            "created_at": (row[4] or "")[:16],
        }
        for row in rows
    ]
    return {"ok": True, "players": players, "last_order": last_uc_order(uid)}


def last_uc_order(user_id):
    uid = _parse_int(user_id, 0) or 0
    try:
        rows = _db_query(
            "SELECT pack, player_id, amount, created_at, status FROM orders "
            "WHERE chat_id=? AND status!='canceled' ORDER BY created_at DESC LIMIT 30",
            (uid,),
        )
    except Exception:
        return None
    chosen = None
    for pack, player_id, amount, created_at, status in rows:
        if uc_amount_from_pack(pack) > 0 or "Мікс UC" in str(pack or "") or "UC" in str(pack or ""):
            chosen = (pack, player_id, amount, created_at, status)
            break
    if not chosen and rows:
        chosen = rows[0]
    if not chosen:
        return None
    pack, player_id, amount, created_at, status = chosen
    items = []
    if pack in (_ctx.get("all_packs") or {}):
        items = [pack]
    price_fn = _ctx.get("get_effective_price")
    current_prices = []
    current_total = 0
    for item in items:
        live = 0
        try:
            live = int(price_fn(item) or 0) if price_fn else 0
        except Exception:
            live = 0
        current_prices.append({"pack": item, "price": live})
        current_total += live
    return {
        "pack": pack or "",
        "player_id": player_id or "",
        "amount": amount or "",
        "created_at": (created_at or "")[:16],
        "status": status or "",
        "items": items,
        "current_price": current_total if items else None,
        "current_prices": current_prices,
    }


def save_player_id(user_id, player_id, label=""):
    uid = _parse_int(user_id, 0) or 0
    pid = str(player_id or "").strip()
    if uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    if not valid_saved_player_id(pid):
        return {"ok": False, "error": "Ігровий ID повинен містити від 5 до 16 цифр"}
    clean_label = str(label or "").strip()[:32]
    now = _now()
    existing = _db_query_one(
        "SELECT id, label FROM saved_player_ids WHERE user_id=? AND player_id=?",
        (uid, pid),
    )
    if existing:
        new_label = clean_label or (existing[1] or "Основа")
        _db_exec(
            "UPDATE saved_player_ids SET label=?, last_used_at=? WHERE id=?",
            (new_label, now, existing[0]),
        )
        return list_saved_players(uid)
    count_row = _db_query_one("SELECT COUNT(*) FROM saved_player_ids WHERE user_id=?", (uid,))
    count = int(count_row[0] or 0) if count_row else 0
    if count >= SAVED_PLAYER_CAP:
        return {"ok": False, "error": f"Можна зберегти максимум {SAVED_PLAYER_CAP} ID"}
    if not clean_label:
        clean_label = "Основа" if count == 0 else "ID"
    _db_exec(
        "INSERT INTO saved_player_ids (user_id, player_id, label, last_used_at, created_at) VALUES (?,?,?,?,?)",
        (uid, pid, clean_label, now, now),
    )
    return list_saved_players(uid)


def delete_saved_player(user_id, player_id=None, row_id=None):
    uid = _parse_int(user_id, 0) or 0
    pid = str(player_id or "").strip()
    rid = _parse_int(row_id, 0) or 0
    if uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    if rid:
        _db_exec("DELETE FROM saved_player_ids WHERE id=? AND user_id=?", (rid, uid))
    elif pid:
        _db_exec("DELETE FROM saved_player_ids WHERE user_id=? AND player_id=?", (uid, pid))
    else:
        return {"ok": False, "error": "Не вказано ID"}
    return list_saved_players(uid)


def autosave_player_id(user_id, player_id, is_gift=False):
    if is_gift:
        return False
    uid = _parse_int(user_id, 0) or 0
    pid = str(player_id or "").strip()
    if uid <= 0 or not valid_saved_player_id(pid):
        return False
    try:
        existing = _db_query_one(
            "SELECT id FROM saved_player_ids WHERE user_id=? AND player_id=?",
            (uid, pid),
        )
        now = _now()
        if existing:
            _db_exec("UPDATE saved_player_ids SET last_used_at=? WHERE id=?", (now, existing[0]))
            return True
        count_row = _db_query_one("SELECT COUNT(*) FROM saved_player_ids WHERE user_id=?", (uid,))
        count = int(count_row[0] or 0) if count_row else 0
        if count >= SAVED_PLAYER_CAP:
            return False
        label = "Основа" if count == 0 else "ID"
        _db_exec(
            "INSERT INTO saved_player_ids (user_id, player_id, label, last_used_at, created_at) VALUES (?,?,?,?,?)",
            (uid, pid, label, now, now),
        )
        return True
    except Exception as exc:
        logging.warning(f"autosave player id failed: {exc}")
        return False


def save_order_gift(order_id, gift_note=""):
    order_id = str(order_id or "").strip()
    if not order_id:
        return False
    note = str(gift_note or "").strip()[:GIFT_NOTE_MAX]
    _db_exec(
        "INSERT OR REPLACE INTO order_gifts (order_id, is_gift, gift_note, created_at) VALUES (?,?,?,?)",
        (order_id, 1, note, _now()),
    )
    return True


def get_order_gift(order_id):
    order_id = str(order_id or "").strip()
    if not order_id:
        return None
    try:
        row = _db_query_one(
            "SELECT is_gift, gift_note FROM order_gifts WHERE order_id=?",
            (order_id,),
        )
    except Exception:
        return None
    if not row or not row[0]:
        return None
    return {"is_gift": 1, "gift_note": row[1] or ""}


def attach_gifts_to_orders(orders):
    result = []
    for order in orders or []:
        item = dict(order)
        gift = get_order_gift(item.get("id"))
        item["is_gift"] = 1 if gift else 0
        item["gift_note"] = (gift or {}).get("gift_note") or ""
        result.append(item)
    return result


def gift_admin_lines(order_id, player_id=""):
    gift = get_order_gift(order_id)
    if not gift:
        return ""
    note = gift.get("gift_note") or ""
    lines = f"\n🎁 ПОДАРУНОК\n🎮 ID отримувача: {player_id}"
    if note:
        lines += f"\n💌 {note}"
    return lines


def _live_feed_item(kind, pack, stamp, rating=None, now=None):
    item = {
        "kind": kind,
        "pack": public_pack_label(pack),
        "created_at": (stamp or "")[:19],
        "relative": relative_time_uk(stamp, now=now),
        "rating": int(rating) if rating else None,
    }
    return {key: item[key] for key in LIVE_FEED_ALLOWED_KEYS}


def get_live_feed(now=None):
    now = now or datetime.now()
    items = []
    try:
        order_rows = _db_query(
            "SELECT pack, completed_at, created_at, id FROM orders WHERE status='done' "
            "ORDER BY COALESCE(completed_at, created_at) DESC LIMIT 10"
        )
    except Exception:
        order_rows = []
    review_by_order = {}
    try:
        review_rows = _db_query(
            "SELECT order_id, rating FROM reviews WHERE rating IS NOT NULL AND rating>0"
        )
        for order_id, rating in review_rows:
            if order_id:
                review_by_order[str(order_id)] = _parse_int(rating, 0) or 0
    except Exception:
        review_rows = []
    for pack, completed_at, created_at, order_id in order_rows:
        stamp = completed_at or created_at
        items.append(_live_feed_item("order", pack, stamp, review_by_order.get(str(order_id)), now=now))
    try:
        recent_reviews = _db_query(
            "SELECT reviews.order_id, reviews.rating, orders.pack, orders.completed_at, orders.created_at "
            "FROM reviews LEFT JOIN orders ON orders.id = reviews.order_id "
            "WHERE reviews.rating IS NOT NULL AND reviews.rating>0 "
            "ORDER BY COALESCE(orders.completed_at, orders.created_at) DESC LIMIT 10"
        )
    except Exception:
        recent_reviews = []
    seen_review_orders = {str(row[3]) for row in order_rows}
    for order_id, rating, pack, completed_at, created_at in recent_reviews:
        if not order_id or str(order_id) in seen_review_orders:
            continue
        if not pack:
            continue
        items.append(_live_feed_item("review", pack, completed_at or created_at, rating, now=now))
        seen_review_orders.add(str(order_id))
    items = items[:10]
    total_done = 0
    try:
        row = _db_query_one("SELECT COUNT(*) FROM orders WHERE status='done'")
        total_done = int(row[0] or 0) if row else 0
    except Exception:
        total_done = 0
    avg_rating = 0.0
    try:
        row = _db_query_one("SELECT AVG(rating) FROM reviews WHERE rating IS NOT NULL AND rating>0")
        if row and row[0] is not None:
            avg_rating = round(float(row[0]), 1)
    except Exception:
        avg_rating = 0.0
    return {
        "ok": True,
        "items": items,
        "total_done_orders": total_done,
        "avg_rating": avg_rating,
    }


def list_price_alerts(user_id):
    uid = _parse_int(user_id, 0) or 0
    try:
        rows = _db_query(
            "SELECT id, alert_type, pack_key, baseline_price, active, created_at, last_notified_at "
            "FROM price_alerts WHERE user_id=? AND active=1 ORDER BY id DESC",
            (uid,),
        )
    except Exception:
        rows = []
    alerts = [
        {
            "id": row[0],
            "alert_type": row[1] or "",
            "pack_key": row[2] or "",
            "baseline_price": float(row[3] or 0),
            "active": bool(row[4]),
            "created_at": (row[5] or "")[:16],
            "last_notified_at": (row[6] or "")[:16],
        }
        for row in rows
    ]
    return {"ok": True, "alerts": alerts}


def toggle_price_alert(user_id, alert_type, pack_key=""):
    uid = _parse_int(user_id, 0) or 0
    kind = str(alert_type or "").strip()
    key = str(pack_key or "").strip()
    if uid <= 0:
        return {"ok": False, "error": "Невірний user_id"}
    if kind not in ("price_drop", "new_rp"):
        return {"ok": False, "error": "Невірний тип сповіщення"}
    if kind == "new_rp":
        key = NEW_RP_PACK_KEY
    known = _ctx.get("all_packs") or {}
    if kind == "price_drop" and key not in known:
        return {"ok": False, "error": "Пак не знайдено"}
    prices = live_pack_prices()
    baseline = float(prices.get(key) or 0) if kind == "price_drop" else 0.0
    existing = _db_query_one(
        "SELECT id, active FROM price_alerts WHERE user_id=? AND alert_type=? AND pack_key=?",
        (uid, kind, key),
    )
    now = _now()
    if existing:
        new_active = 0 if existing[1] else 1
        if new_active:
            _db_exec(
                "UPDATE price_alerts SET active=1, baseline_price=?, created_at=?, last_notified_at=? WHERE id=?",
                (baseline, now, "", existing[0]),
            )
        else:
            _db_exec("UPDATE price_alerts SET active=0 WHERE id=?", (existing[0],))
        payload = list_price_alerts(uid)
        payload["active"] = bool(new_active)
        payload["alert_type"] = kind
        payload["pack_key"] = key
        return payload
    _db_exec(
        "INSERT INTO price_alerts (user_id, alert_type, pack_key, baseline_price, active, created_at, last_notified_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (uid, kind, key, baseline, 1, now, ""),
    )
    payload = list_price_alerts(uid)
    payload["active"] = True
    payload["alert_type"] = kind
    payload["pack_key"] = key
    return payload


def price_alert_counts():
    counts = {"price_drop": 0, "new_rp": 0}
    try:
        rows = _db_query(
            "SELECT alert_type, COUNT(*) FROM price_alerts WHERE active=1 GROUP BY alert_type"
        )
        for alert_type, count in rows:
            if alert_type in counts:
                counts[alert_type] = int(count or 0)
    except Exception:
        pass
    return {"ok": True, "counts": counts, "price_drop": counts["price_drop"], "new_rp": counts["new_rp"]}


def check_and_notify_price_drops(new_prices=None, now=None):
    now = now or datetime.now()
    prices = new_prices if isinstance(new_prices, dict) else live_pack_prices()
    threshold = _parse_int(_get_setting("price_drop_alert_min_uah", "10"), 10) or 10
    try:
        rows = _db_query(
            "SELECT id, user_id, pack_key, baseline_price, last_notified_at FROM price_alerts "
            "WHERE active=1 AND alert_type='price_drop'"
        )
    except Exception as exc:
        logging.warning(f"price drop scan failed: {exc}")
        return {"ok": False, "notified": 0, "error": str(exc)}
    notified = 0
    skipped = 0
    for row_id, user_id, pack_key, baseline, last_notified in rows:
        uid = _parse_int(user_id, 0) or 0
        pack = str(pack_key or "")
        old_price = _parse_float(baseline, 0) or 0
        new_price = _parse_float(prices.get(pack), None)
        if uid <= 0 or not pack or new_price is None:
            skipped += 1
            continue
        drop = old_price - float(new_price)
        if drop < threshold:
            skipped += 1
            continue
        if last_notified:
            last_dt = _parse_dt(last_notified)
            if last_dt and (now - last_dt) < timedelta(hours=24):
                skipped += 1
                continue
        pack_name = public_pack_label(pack)
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "price_drop", pack=pack_name, old=int(old_price), new=int(new_price))
        except Exception:
            text = (
                f"📉 Ціна на {pack_name} знизилась: було {int(old_price)} грн → стало {int(new_price)} грн! "
                "Встигни забрати в Mini App."
            )
        ok, _kind, _detail = send_telegram_message(uid, text, attach_shop_button=True)
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        _db_exec(
            "UPDATE price_alerts SET baseline_price=?, last_notified_at=? WHERE id=?",
            (float(new_price), stamp, row_id),
        )
        if ok:
            notified += 1
        time.sleep(0.05)
    return {"ok": True, "notified": notified, "skipped": skipped}


def notify_new_rp_subscribers(custom_text=None):
    custom = str(custom_text or "").strip()
    text = custom or DEFAULT_NEW_RP_MESSAGE
    if len(text) > 3500:
        return {"ok": False, "error": "Текст повідомлення задовгий"}
    try:
        rows = _db_query(
            "SELECT id, user_id FROM price_alerts WHERE active=1 AND alert_type='new_rp'"
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc), "sent": 0}
    sent = blocked = failed = 0
    stamp = _now()
    for row_id, user_id in rows:
        uid = _parse_int(user_id, 0) or 0
        if uid <= 0 or _is_banned(uid):
            failed += 1
            continue
        send_text = text
        if not custom:
            try:
                import i18n as _i18n
                send_text = _i18n.tu(uid, "new_rp")
            except Exception:
                send_text = text
        ok, kind, _detail = send_telegram_message(uid, send_text, attach_shop_button=True)
        _db_exec("UPDATE price_alerts SET last_notified_at=? WHERE id=?", (stamp, row_id))
        if ok:
            sent += 1
        elif kind == "blocked":
            blocked += 1
        else:
            failed += 1
        time.sleep(0.05)
    return {
        "ok": True,
        "sent": sent,
        "blocked": blocked,
        "failed": failed,
        "total": len(rows),
        "message": f"Сповіщено підписників нового RP: {sent}",
    }


def _growth_worker_loop():
    while True:
        try:
            remind_abandoned_carts()
        except Exception as exc:
            logging.warning(f"abandoned cart worker: {exc}")
        try:
            notify_delayed_orders()
        except Exception as exc:
            logging.warning(f"order delay worker: {exc}")
        try:
            send_review_reminders()
        except Exception as exc:
            logging.warning(f"review reminder worker: {exc}")
        try:
            scan_completed_orders_for_rewards()
        except Exception as exc:
            logging.warning(f"order rewards worker: {exc}")
        try:
            if auto_pricing_enabled():
                fetch_monobank_usd_uah()
        except Exception as exc:
            logging.warning(f"rate refresh worker: {exc}")
        try:
            check_and_notify_price_drops()
        except Exception as exc:
            logging.warning(f"price drop worker: {exc}")
        try:
            send_dormant_winback_reminders()
        except Exception as exc:
            logging.warning(f"dormant winback worker: {exc}")
        time.sleep(60)


def quote_referral_checkout(user_id, payable_uah, use_balance=False, requested_uah=None):
    payable = max(0.0, round(_parse_float(payable_uah, 0.0) or 0.0, 2))
    balance = get_referral_balance(user_id)["balance_uah"]
    requested = _parse_float(requested_uah, None)
    if not use_balance and (requested is None or requested <= 0):
        return {
            "ok": True,
            "balance_uah": balance,
            "applied_uah": 0.0,
            "payable_uah": payable,
            "fully_covered": False,
        }
    if requested is None:
        want = min(balance, payable)
    else:
        want = max(0.0, round(requested, 2))
    applied = round(min(want, balance, payable), 2)
    remaining = round(max(0.0, payable - applied), 2)
    if applied <= 0:
        return {
            "ok": False,
            "error": "Реферальний баланс недостатній або вже використано",
            "balance_uah": balance,
            "applied_uah": 0.0,
            "payable_uah": payable,
            "fully_covered": False,
        }
    return {
        "ok": True,
        "balance_uah": balance,
        "applied_uah": applied,
        "payable_uah": remaining,
        "fully_covered": remaining <= 0 and applied > 0,
    }


def hold_referral_for_order(user_id, order_id, amount_uah):
    uid = _parse_int(user_id, 0) or 0
    order_id = str(order_id or "").strip()
    amount = round(_parse_float(amount_uah, 0.0) or 0.0, 2)
    if uid <= 0 or not order_id:
        return {"ok": False, "error": "Невірні дані реферальної оплати"}
    if amount <= 0:
        return {"ok": True, "applied_uah": 0.0, "already": False}
    with _referral_lock:
        existing = None
        try:
            existing = _db_query_one(
                "SELECT amount_uah, status FROM referral_order_holds WHERE order_id=?",
                (order_id,),
            )
        except Exception:
            existing = None
        if existing:
            status = str(existing[1] or "")
            held = round(_parse_float(existing[0], 0.0) or 0.0, 2)
            if status == "held":
                return {"ok": True, "applied_uah": held, "already": True}
            return {"ok": False, "error": "Реферальну оплату вже оброблено"}
        _ensure_referral_balance_row(uid)
        cur = _db_exec(
            "UPDATE referral_balances SET balance_uah=ROUND(balance_uah-?, 2), updated_at=? WHERE user_id=? AND (ROUND(balance_uah, 2) + 0.009) >= ?",
            (amount, _now(), uid, amount),
        )
        if _cursor_rowcount(cur) <= 0:
            return {"ok": False, "error": "Недостатньо коштів на реферальному балансі"}
        try:
            _db_exec(
                "INSERT INTO referral_order_holds (order_id, user_id, amount_uah, status, created_at, refunded_at) VALUES (?,?,?,?,?,?)",
                (order_id, uid, amount, "held", _now(), ""),
            )
        except Exception as exc:
            _db_exec(
                "UPDATE referral_balances SET balance_uah=balance_uah+?, updated_at=? WHERE user_id=?",
                (amount, _now(), uid),
            )
            logging.warning(f"referral hold insert failed: {exc}")
            return {"ok": False, "error": "Не вдалося зарезервувати реферальний баланс"}
    return {"ok": True, "applied_uah": amount, "already": False, "balance_uah": get_referral_balance(uid)["balance_uah"]}


def refund_referral_for_order(order_id):
    order_id = str(order_id or "").strip()
    if not order_id:
        return {"ok": False, "refunded_uah": 0.0}
    with _referral_lock:
        row = None
        try:
            row = _db_query_one(
                "SELECT user_id, amount_uah, status FROM referral_order_holds WHERE order_id=?",
                (order_id,),
            )
        except Exception:
            row = None
        if not row:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        uid = _parse_int(row[0], 0) or 0
        amount = round(_parse_float(row[1], 0.0) or 0.0, 2)
        status = str(row[2] or "")
        if status == "refunded":
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        if status != "held" or amount <= 0 or uid <= 0:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        cur = _db_exec(
            "UPDATE referral_order_holds SET status='refunded', refunded_at=? WHERE order_id=? AND status='held'",
            (_now(), order_id),
        )
        if _cursor_rowcount(cur) <= 0:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        _ensure_referral_balance_row(uid)
        _db_exec(
            "UPDATE referral_balances SET balance_uah=balance_uah+?, updated_at=? WHERE user_id=?",
            (amount, _now(), uid),
        )
    return {"ok": True, "refunded_uah": amount, "already": False, "user_id": uid}


def order_referral_paid_uah(order_id):
    order_id = str(order_id or "").strip()
    if not order_id:
        return 0.0
    try:
        row = _db_query_one(
            "SELECT amount_uah, status FROM referral_order_holds WHERE order_id=?",
            (order_id,),
        )
        if row and str(row[1] or "") == "held":
            return round(_parse_float(row[0], 0.0) or 0.0, 2)
    except Exception:
        pass
    try:
        row = _db_query_one("SELECT referral_paid_uah FROM orders WHERE id=?", (order_id,))
        if row:
            return round(_parse_float(row[0], 0.0) or 0.0, 2)
    except Exception:
        pass
    return 0.0


def attach_referral_payment_to_orders(orders):
    orders = list(orders or [])
    ids = [str(item.get("id") or "") for item in orders if item.get("id")]
    holds = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        try:
            rows = _db_query(
                f"SELECT order_id, amount_uah, status FROM referral_order_holds WHERE order_id IN ({placeholders})",
                tuple(ids),
            )
            for order_id, amount, status in rows or []:
                holds[str(order_id)] = {
                    "referral_paid_uah": round(_parse_float(amount, 0.0) or 0.0, 2),
                    "referral_hold_status": str(status or ""),
                }
        except Exception:
            holds = {}
    for item in orders:
        extra = holds.get(str(item.get("id") or "")) or {}
        paid = extra.get("referral_paid_uah")
        if paid is None:
            paid = _parse_float(item.get("referral_paid_uah"), 0.0) or 0.0
        item["referral_paid_uah"] = round(float(paid or 0.0), 2)
        original = _parse_float(item.get("original_amount"), None)
        if original is None:
            try:
                remaining = float(str(item.get("amount") or 0).replace(",", "."))
            except Exception:
                remaining = 0.0
            original = round(remaining + float(item["referral_paid_uah"] or 0.0), 2)
        item["original_amount"] = original
        item["referral_hold_status"] = extra.get("referral_hold_status") or ""
    return orders


def notify_happy_hour_price_subscribers(pct, ends_at=""):
    pct = _parse_int(pct, 0) or 0
    text = (
        f"🔥 Щасливі години вже діють: −{pct}% на PUBG-паки!\n"
        "Ціни в магазині вже знижені. Встигни забрати вигідний пак 🌸"
    )
    if ends_at:
        text += f"\nДо {ends_at}"
    sent = blocked = failed = 0
    for uid in sorted(_price_alert_subscriber_ids()):
        if uid <= 0 or _is_banned(uid):
            continue
        ok, kind, _detail = send_telegram_message(uid, text, attach_shop_button=True)
        if ok:
            sent += 1
        elif kind == "blocked":
            blocked += 1
        else:
            failed += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent, "blocked": blocked, "failed": failed}


def _last_done_order(user_id):
    uid = _parse_int(user_id, 0) or 0
    if uid <= 0:
        return None
    try:
        return _db_query_one(
            "SELECT id, pack, created_at FROM orders WHERE chat_id=? AND status='done' ORDER BY created_at DESC LIMIT 1",
            (uid,),
        )
    except Exception:
        return None


def send_dormant_winback_reminders(now=None, cooldown_days=30, min_idle_days=14):
    now = now or datetime.now()
    sent = 0
    skipped = 0
    dormant = dormant_buyer_ids(min_idle_days, now=now)
    mini = _miniapp_url()
    try:
        import shop_plus as _shop_plus
        mini = _shop_plus.miniapp_deeplink("") or mini
    except Exception:
        pass
    for uid in sorted(dormant):
        if uid <= 0 or _is_banned(uid):
            skipped += 1
            continue
        last_sent = None
        try:
            row = _db_query_one(
                "SELECT last_sent_at FROM dormant_winback_reminders WHERE user_id=?",
                (uid,),
            )
            last_sent = _parse_dt(row[0]) if row else None
        except Exception:
            last_sent = None
        if last_sent and (now - last_sent).total_seconds() < max(1, int(cooldown_days or 30)) * 86400:
            skipped += 1
            continue
        last_order = _last_done_order(uid)
        pack = str((last_order[1] if last_order else "") or "")
        order_id = str((last_order[0] if last_order else "") or "")
        slug = ""
        try:
            import shop_plus as _shop_plus
            slug = _shop_plus.startapp_slug_for_pack(pack) if pack else ""
        except Exception:
            slug = ""
        markup = None
        try:
            import shop_plus as _shop_plus
            buttons = [[_shop_plus.dm_miniapp_button("🔁 Повторити останнє замовлення", slug)]]
            if slug:
                buttons.append([_shop_plus.dm_miniapp_button("🌸 Відкрити магазин", "")])
            markup = {"inline_keyboard": buttons}
        except Exception:
            markup = None
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "dormant")
            buttons = [[_shop_plus.dm_miniapp_button(_i18n.tu(uid, "repeat_last"), slug)]]
            if slug:
                buttons.append([_shop_plus.dm_miniapp_button(_i18n.tu(uid, "open_shop"), "")])
            markup = {"inline_keyboard": buttons}
        except Exception:
            text = (
                "Привіт! Давно не бачились у Nezuko UC Shop 🌸\n\n"
                "Якщо знову потрібні UC, Prime чи Telegram Premium — магазин відкритий, видача як завжди швидка.\n"
                "Можеш повторити останнє замовлення в один клік."
            )
        ok, _kind, _detail = send_telegram_message(uid, text, reply_markup=markup, attach_shop_button=not bool(markup))
        try:
            _db_exec(
                "INSERT OR REPLACE INTO dormant_winback_reminders (user_id, last_sent_at, last_order_id) VALUES (?,?,?)",
                (uid, now.strftime("%Y-%m-%d %H:%M:%S"), order_id),
            )
        except Exception:
            pass
        if ok:
            sent += 1
        else:
            skipped += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent, "skipped": skipped, "candidates": len(dormant)}


def start_background_jobs():
    global _jobs_started
    with _jobs_lock:
        if _jobs_started:
            return
        _jobs_started = True
    threading.Thread(target=_growth_worker_loop, daemon=True, name="growth-jobs").start()
    logging.info("Growth background jobs started")


async def job_queue_tick(context=None):
    try:
        remind_abandoned_carts()
        notify_delayed_orders()
        send_review_reminders()
        scan_completed_orders_for_rewards()
        if auto_pricing_enabled():
            fetch_monobank_usd_uah()
        check_and_notify_price_drops()
        send_dormant_winback_reminders()
    except Exception as exc:
        logging.warning(f"growth job_queue tick: {exc}")
