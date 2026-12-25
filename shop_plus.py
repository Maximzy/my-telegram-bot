"""PUBG pass catalog sections and zero-cost growth/UX helpers.

Independent of payment_service.py, Monobank verification, and FazerCards.
VIP access is sold as a normal pending order; activation happens only after
the existing completion flow marks the order done.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from db_compat import sql_amount_int

RP_PACKS = {
    "👑 Royal Pass (RP) - 220 грн": 220,
    "👑 Royal Pass Plus (RP+) - 420 грн": 420,
}
BONUS_PASS_PACKS = {
    "🎁 Бонус Пасс (Bonus Pass) - 99 грн": 99,
}
VIP_PACKS = {
    "VIP Сквад (30 днів) - 99 грн": 99,
    "VIP Завойовник (30 днів) - 199 грн": 199,
    "VIP Імператор (30 днів) - 349 грн": 349,
}
PASS_PACKS = {**RP_PACKS, **BONUS_PASS_PACKS}

VIP_TIER_BY_PACK = {
    "VIP Сквад (30 днів) - 99 грн": 1,
    "VIP Завойовник (30 днів) - 199 грн": 2,
    "VIP Імператор (30 днів) - 349 грн": 3,
}
VIP_ICON_BY_TIER = {
    1: "/vip_squad.png",
    2: "/vip_conqueror.png",
    3: "/vip_emperor.png",
}
VIP_PACK_BY_TIER = {tier: pack for pack, tier in VIP_TIER_BY_PACK.items()}

QUICK_REPLIES = [
    "Очікуйте 5 хв, видаю замовлення",
    "Перевірте, будь ласка, ваш Player ID",
    "UC вже на акаунті — перевірте пошту в грі!",
    "Дякуємо за замовлення! Залиште відгук, будь ласка ❤️",
]

HAPPY_HOUR_MAX_PCT = 5
CLAN_MAX_PCT = 5
VIP_DISCOUNT_MAX_PCT = 5
VIP_POINTS_MAX_PCT = 5
PRIME_REMINDER_DAYS = {1: 28, 3: 85, 6: 175, 12: 360}
SRC_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
FULFILLMENT_TTL_SEC = 45
LEADERBOARD_TTL_SEC = 45
CHANNEL_MEMBER_OK = {"creator", "administrator", "member", "restricted"}

_ctx = {}
_fulfillment_cache = {"at": 0.0, "payload": None}
_leaderboard_cache = {"at": 0.0, "month": "", "payload": None, "rows": None, "vip_map": None}
_leaderboard_lock = threading.Lock()
_vip_catalog_cache = {"at": 0.0, "payload": None}
_vip_catalog_lock = threading.Lock()
VIP_CATALOG_TTL_SEC = 45
_jobs_started = False
_jobs_lock = threading.Lock()
_channel_member_cache = {}


def configure(**kwargs):
    _ctx.update(kwargs)


def _db_query(sql, params=()):
    return _ctx["db_query"](sql, params)


def _db_query_one(sql, params=()):
    return _ctx["db_query_one"](sql, params)


def _db_exec(sql, params=()):
    return _ctx["db_exec"](sql, params)


def _get_setting(key, default=""):
    fn = _ctx.get("get_setting")
    if fn:
        return fn(key, default)
    return default


def _set_setting(key, value):
    fn = _ctx.get("set_setting")
    if fn:
        return fn(key, str(value))
    return None


def _now():
    fn = _ctx.get("created_at_now")
    if fn:
        return fn()
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_int(value, default=None):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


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


def _parse_dt(stamp):
    text = str(stamp or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19] if fmt != "%Y-%m-%d" else text[:10], fmt)
        except Exception:
            continue
    return None


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _id_type():
    try:
        from db_compat import USE_POSTGRES
        return "BIGINT" if USE_POSTGRES else "INTEGER"
    except Exception:
        return "INTEGER"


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
            logging.warning(f"shop_plus schema: could not add {table}.{column}: {exc}")


def ensure_schema():
    id_type = _id_type()
    statements = [
        f"""CREATE TABLE IF NOT EXISTS user_vip (
            user_id {id_type} PRIMARY KEY,
            tier INTEGER DEFAULT 0,
            expires_at TEXT,
            granted_at TEXT,
            source TEXT,
            order_id TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS prime_renewal_reminders (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            sent_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS channel_posts (
            kind TEXT,
            ref_id TEXT,
            posted_at TEXT,
            PRIMARY KEY (kind, ref_id)
        )""",
        f"""CREATE TABLE IF NOT EXISTS monthly_leaderboard_rewards (
            month_key TEXT,
            user_id {id_type},
            rank INTEGER,
            coupon_code TEXT,
            issued_at TEXT,
            PRIMARY KEY (month_key, user_id)
        )""",
        f"""CREATE TABLE IF NOT EXISTS order_share_notices (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            sent_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS vip_weekly_spins (
            user_id {id_type} PRIMARY KEY,
            week_key TEXT,
            granted_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS vip_order_activations (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            tier INTEGER,
            activated_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS vip_emperor_gifts (
            user_id {id_type},
            month_key TEXT,
            coupon_code TEXT,
            issued_at TEXT,
            PRIMARY KEY (user_id, month_key)
        )""",
        f"""CREATE TABLE IF NOT EXISTS vip_renewal_reminders (
            user_id {id_type},
            expires_at TEXT,
            sent_at TEXT,
            PRIMARY KEY (user_id, expires_at)
        )""",
        f"""CREATE TABLE IF NOT EXISTS premium_renewal_reminders (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            months INTEGER,
            sent_at TEXT
        )""",
    ]
    for sql in statements:
        try:
            _db_exec(sql)
        except Exception as exc:
            logging.warning(f"shop_plus schema create failed: {exc}")
    _ensure_column("user_profile", "acquisition_source", "TEXT")
    _ensure_column("user_profile", "acquisition_at", "TEXT")
    seed_vip_price_overrides()


def is_vip_pack(pack):
    name = str(pack or "")
    if name in VIP_PACKS or name in VIP_TIER_BY_PACK:
        return True
    return any(token in name for token in ("VIP Сквад", "VIP Завойовник", "VIP Імператор", "VIP I", "VIP II", "VIP III"))


def is_pass_pack(pack):
    name = str(pack or "")
    return name in PASS_PACKS or "Royal Pass" in name or "Бонус Пасс" in name


def is_pubg_discount_pack(pack):
    name = str(pack or "")
    if not name or is_vip_pack(name):
        return False
    gifts = _ctx.get("gift_packs") or {}
    if name in gifts:
        return False
    pubg = _ctx.get("pubg_packs") or {}
    if pubg:
        return name in pubg
    return True


def vip_tier_for_pack(pack):
    name = str(pack or "")
    if name in VIP_TIER_BY_PACK:
        return VIP_TIER_BY_PACK[name]
    if "Імператор" in name or "VIP III" in name:
        return 3
    if "Завойовник" in name or "VIP II" in name:
        return 2
    if "Сквад" in name or "VIP I" in name:
        return 1
    return 0


def vip_defaults():
    return {
        1: {
            "tier": 1,
            "name": "VIP Сквад",
            "title": "Рівень 1 — VIP Сквад",
            "price": 99,
            "days": 30,
            "discount_pct": 0,
            "points_pct": 1,
            "weekly_spins": 1,
            "referral_extra_pct": 0,
            "priority": 1,
            "support_priority": 0,
            "monthly_gift": 0,
            "icon": "/vip_squad.png",
            "summary": "Офіційний вступний VIP-статус Nezuko UC Shop.",
        },
        2: {
            "tier": 2,
            "name": "VIP Завойовник",
            "title": "Рівень 2 — VIP Завойовник",
            "price": 199,
            "days": 30,
            "discount_pct": 2,
            "points_pct": 2,
            "weekly_spins": 2,
            "referral_extra_pct": 2,
            "priority": 2,
            "support_priority": 0,
            "monthly_gift": 0,
            "icon": "/vip_conqueror.png",
            "summary": "Розширений преміальний статус для активних гравців.",
        },
        3: {
            "tier": 3,
            "name": "VIP Імператор",
            "title": "Рівень 3 — VIP Імператор",
            "price": 349,
            "days": 30,
            "discount_pct": 3,
            "points_pct": 3,
            "weekly_spins": 3,
            "referral_extra_pct": 2,
            "priority": 3,
            "support_priority": 1,
            "monthly_gift": 1,
            "icon": "/vip_emperor.png",
            "summary": "Найвищий елітний статус програми лояльності Nezuko UC Shop.",
        },
    }


def vip_tier_config(tier):
    tier = _parse_int(tier, 0) or 0
    base = vip_defaults().get(tier)
    if not base:
        return None
    prefix = f"vip{tier}_"
    cfg = dict(base)
    cfg["price"] = max(1, _parse_int(_get_setting(prefix + "price", str(base["price"])), base["price"]) or base["price"])
    cfg["days"] = max(1, min(365, _parse_int(_get_setting(prefix + "days", str(base["days"])), base["days"]) or base["days"]))
    cfg["discount_pct"] = max(0, min(VIP_DISCOUNT_MAX_PCT, _parse_int(_get_setting(prefix + "discount_pct", str(base["discount_pct"])), base["discount_pct"]) or 0))
    cfg["points_pct"] = max(0, min(VIP_POINTS_MAX_PCT, _parse_int(_get_setting(prefix + "points_pct", str(base["points_pct"])), base["points_pct"]) or 0))
    cfg["weekly_spins"] = max(0, min(7, _parse_int(_get_setting(prefix + "weekly_spins", str(base["weekly_spins"])), base["weekly_spins"]) or 0))
    cfg["referral_extra_pct"] = max(0, min(5, _parse_float(_get_setting(prefix + "referral_extra_pct", str(base["referral_extra_pct"])), base["referral_extra_pct"]) or 0))
    return cfg


def all_vip_tiers():
    return [vip_tier_config(t) for t in (1, 2, 3)]


def seed_vip_price_overrides():
    for tier, pack in VIP_PACK_BY_TIER.items():
        cfg = vip_tier_config(tier)
        if not cfg:
            continue
        try:
            existing = _db_query_one("SELECT price FROM price_overrides WHERE pack_name=?", (pack,))
            if existing:
                continue
            _db_exec(
                "INSERT OR IGNORE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)",
                (pack, int(cfg["price"]), _now()),
            )
        except Exception:
            pass


def public_settings():
    happy = get_happy_hour()
    return {
        "channel_gate_enabled": 1 if _get_setting("channel_gate_enabled", "0") == "1" else 0,
        "channel_id": shop_channel_id(),
        "happy_hour": happy,
        "clan_discount_enabled": 1 if _get_setting("clan_discount_enabled", "1") != "0" else 0,
        "clan_discount_pct": max(0, min(CLAN_MAX_PCT, _parse_int(_get_setting("clan_discount_pct", "3"), 3) or 0)),
        "clan_min_items": max(2, _parse_int(_get_setting("clan_min_items", "3"), 3) or 3),
        "clan_min_uah": max(1, _parse_int(_get_setting("clan_min_uah", "1500"), 1500) or 1500),
        "vip_tiers": all_vip_tiers(),
        "quick_replies": list(QUICK_REPLIES),
        "fulfillment": get_fulfillment_badge(),
        "leaderboard_reward_text": "Топ-3 місяця отримують статус і одноразовий купон −5%. Без грошових виплат.",
    }


def save_settings(data):
    data = data if isinstance(data, dict) else {}
    if "channel_gate_enabled" in data:
        _set_setting("channel_gate_enabled", "1" if _truthy(data.get("channel_gate_enabled")) else "0")
    if "channel_id" in data:
        channel = str(data.get("channel_id") or "").strip()
        if channel and not re.fullmatch(r"(@?[A-Za-z0-9_]{4,64}|-?\d{5,20})", channel):
            return {"ok": False, "error": "Невірний канал"}
        _set_setting("channel_id", channel)
    if "clan_discount_enabled" in data:
        _set_setting("clan_discount_enabled", "1" if _truthy(data.get("clan_discount_enabled")) else "0")
    int_fields = {
        "clan_discount_pct": (0, CLAN_MAX_PCT),
        "clan_min_items": (2, 20),
        "clan_min_uah": (1, 100000),
    }
    for key, (lo, hi) in int_fields.items():
        if key not in data:
            continue
        val = _parse_int(data.get(key), None)
        if val is None or val < lo or val > hi:
            return {"ok": False, "error": f"Невірне значення: {key}"}
        _set_setting(key, str(val))
    vip_payload = data.get("vip_tiers")
    if isinstance(vip_payload, list):
        for item in vip_payload:
            if not isinstance(item, dict):
                continue
            tier = _parse_int(item.get("tier"), 0) or 0
            if tier not in (1, 2, 3):
                continue
            prefix = f"vip{tier}_"
            price = _parse_int(item.get("price"), None)
            days = _parse_int(item.get("days"), None)
            discount = _parse_int(item.get("discount_pct"), None)
            points = _parse_int(item.get("points_pct"), None)
            spins = _parse_int(item.get("weekly_spins"), None)
            extra_ref = _parse_float(item.get("referral_extra_pct"), None)
            if price is not None:
                if price < 1 or price > 100000:
                    return {"ok": False, "error": "Невірна ціна VIP"}
                _set_setting(prefix + "price", str(price))
                pack = VIP_PACK_BY_TIER[tier]
                try:
                    _db_exec(
                        "INSERT OR REPLACE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)",
                        (pack, price, _now()),
                    )
                except Exception as exc:
                    logging.warning(f"vip price override failed: {exc}")
            if days is not None:
                if days < 1 or days > 365:
                    return {"ok": False, "error": "Невірна тривалість VIP"}
                _set_setting(prefix + "days", str(days))
            if discount is not None:
                if discount < 0 or discount > VIP_DISCOUNT_MAX_PCT:
                    return {"ok": False, "error": "Знижка VIP має бути 0–5%"}
                _set_setting(prefix + "discount_pct", str(discount))
            if points is not None:
                if points < 0 or points > VIP_POINTS_MAX_PCT:
                    return {"ok": False, "error": "Бонус балів VIP має бути 0–5%"}
                _set_setting(prefix + "points_pct", str(points))
            if spins is not None:
                if spins < 0 or spins > 7:
                    return {"ok": False, "error": "Невірна кількість VIP-спінів"}
                _set_setting(prefix + "weekly_spins", str(spins))
            if extra_ref is not None:
                if extra_ref < 0 or extra_ref > 5:
                    return {"ok": False, "error": "Додаткова реферальна маржа VIP має бути 0–5%"}
                _set_setting(prefix + "referral_extra_pct", str(round(float(extra_ref), 2)))
    invalidate = _ctx.get("invalidate_prices_cache")
    if invalidate:
        try:
            invalidate()
        except Exception:
            pass
    invalidate_settings_derived_caches()
    return {"ok": True, "settings": public_settings()}


def shop_channel_id():
    configured = str(_get_setting("channel_id", "") or "").strip()
    if configured:
        return configured if configured.startswith("@") or configured.lstrip("-").isdigit() else f"@{configured.lstrip('@')}"
    env_id = str(os.environ.get("CHANNEL_ID") or "").strip()
    if env_id:
        return env_id
    tag = str(_ctx.get("shop_tag") or os.environ.get("SHOP_TAG") or "@NezukoUCShop").strip()
    return tag if tag.startswith("@") else f"@{tag.lstrip('@')}"


def bot_username():
    return str(_ctx.get("bot_username") or os.environ.get("BOT_USERNAME") or "Nezuko_UCShopbot").lstrip("@")


def referral_link(user_id):
    return f"https://t.me/{bot_username()}?start=ref_{int(user_id)}"


def shop_bot_link():
    return f"https://t.me/{bot_username()}"


PACK_STARTAPP_SLUGS = {
    "30 UC - 19 грн": "pack_uc_30",
    "60 UC - 40 грн": "pack_uc_60",
    "120 UC - 78 грн": "pack_uc_120",
    "180 UC - 111 грн": "pack_uc_180",
    "325 UC - 195 грн": "pack_uc_325",
    "660 UC - 389 грн": "pack_uc_660",
    "1800 UC - 960 грн": "pack_uc_1800",
    "3800 UC - 1909 грн": "pack_uc_3800",
    "8100 UC - 3840 грн": "pack_uc_8100",
    "16200 UC - 7599 грн": "pack_uc_16200",
    "24300 UC - 11399 грн": "pack_uc_24300",
    "32400 UC - 15399 грн": "pack_uc_32400",
    "40500 UC - 18999 грн": "pack_uc_40500",
    "81000 UC - 37900 грн": "pack_uc_81000",
    "👑 Prime 1 Місяць - 45 грн": "pack_prime_1",
    "👑 Prime 3 Місяця - 130 грн": "pack_prime_3",
    "👑 Prime 6 Місяців - 250 грн": "pack_prime_6",
    "👑 Prime 12 Місяців - 500 грн": "pack_prime_12",
    "👑 Prime Plus 1 Місяць - 410 грн": "pack_primeplus_1",
    "👑 Prime Plus 3 Місяці - 1200 грн": "pack_primeplus_3",
    "👑 Prime Plus 6 Місяців - 2400 грн": "pack_primeplus_6",
    "👑 Prime Plus 12 Місяців - 4730 грн": "pack_primeplus_12",
    "⭐️ Набір Підйом 1 (170 UC + 900 AG) - 39 грн": "pack_rise_1",
    "⭐️ Набір Підйом 2 (180 UC + 9 міні матеріалів) - 119 грн": "pack_rise_2",
    "⭐️ Набір Підйом 3 (300 UC + 79 міні емблем) - 199 грн": "pack_rise_3",
    "👑 Royal Pass (RP) - 220 грн": "pack_rp",
    "👑 Royal Pass Plus (RP+) - 420 грн": "pack_rpplus",
    "🎁 Бонус Пасс (Bonus Pass) - 99 грн": "pack_bonuspass",
    "VIP Сквад (30 днів) - 99 грн": "pack_vip_1",
    "VIP Завойовник (30 днів) - 199 грн": "pack_vip_2",
    "VIP Імператор (30 днів) - 349 грн": "pack_vip_3",
    "Telegram Premium 3 міс": "pack_prem_3m",
    "Telegram Premium 6 міс": "pack_prem_6m",
    "Telegram Premium 12 міс": "pack_prem_12m",
}
STARTAPP_SLUG_TO_PACK = {slug: pack for pack, slug in PACK_STARTAPP_SLUGS.items()}
STARTAPP_CATEGORIES = {
    "pack_uc": {"kind": "category", "cat": "uc"},
    "pack_prime": {"kind": "category", "cat": "prime"},
    "pack_primeplus": {"kind": "category", "cat": "primeplus"},
    "pack_rise": {"kind": "category", "cat": "rise"},
    "pack_rp": {"kind": "pack", "pack": "👑 Royal Pass (RP) - 220 грн", "cat": "rp"},
    "pack_rpplus": {"kind": "pack", "pack": "👑 Royal Pass Plus (RP+) - 420 грн", "cat": "rpplus"},
    "pack_bonuspass": {"kind": "pack", "pack": "🎁 Бонус Пасс (Bonus Pass) - 99 грн", "cat": "bonuspass"},
    "pack_vip": {"kind": "category", "cat": "vip"},
    "pack_stars": {"kind": "tg", "tg_cat": "stars"},
    "pack_premium": {"kind": "tg", "tg_cat": "premium"},
    "pack_prem_3m": {"kind": "tg_pack", "tg_cat": "premium", "pack_id": "prem_3m", "pack": "Telegram Premium 3 міс"},
    "pack_prem_6m": {"kind": "tg_pack", "tg_cat": "premium", "pack_id": "prem_6m", "pack": "Telegram Premium 6 міс"},
    "pack_prem_12m": {"kind": "tg_pack", "tg_cat": "premium", "pack_id": "prem_12m", "pack": "Telegram Premium 12 міс"},
}
STARTAPP_SERVICES = {
    "svc_wheel": {"kind": "service", "svc": "wheel"},
    "svc_checkin": {"kind": "profile", "pane": "profile", "anchor": "checkin"},
    "svc_bonus": {"kind": "service", "svc": "bonus"},
    "svc_promo": {"kind": "service", "svc": "bonus"},
    "svc_referral": {"kind": "service", "svc": "referral"},
    "svc_points": {"kind": "service", "svc": "points"},
    "svc_top": {"kind": "service", "svc": "top"},
    "svc_calc": {"kind": "service", "svc": "calc"},
    "svc_reviews": {"kind": "service", "svc": "reviews"},
    "svc_support": {"kind": "service", "svc": "support"},
    "svc_help": {"kind": "service", "svc": "help"},
    "svc_policy": {"kind": "service", "svc": "policy"},
}
STARTAPP_ROOT = {"miniapp", "shop", "app", "root"}
CHANNEL_BUTTON_DEFAULTS = {
    "none": "",
    "miniapp": "🌸 Відкрити магазин",
    "shop": "🛒 Відкрити магазин",
    "service": "✨ Відкрити розділ",
}


def startapp_slug_for_pack(pack):
    name = str(pack or "").strip()
    if not name:
        return ""
    if name in PACK_STARTAPP_SLUGS:
        return PACK_STARTAPP_SLUGS[name]
    uc = re.search(r"^(\d+)\s*UC\b", name)
    if uc:
        return f"pack_uc_{uc.group(1)}"
    if "Telegram Premium" in name:
        if "12" in name:
            return "pack_prem_12m"
        if "6" in name:
            return "pack_prem_6m"
        if "3" in name:
            return "pack_prem_3m"
        return "pack_premium"
    if "Prime Plus" in name:
        for months in (12, 6, 3, 1):
            if str(months) in name:
                return f"pack_primeplus_{months}"
        return "pack_primeplus"
    if "Prime" in name:
        for months in (12, 6, 3, 1):
            if str(months) in name:
                return f"pack_prime_{months}"
        return "pack_prime"
    if "Royal Pass Plus" in name or "RP+" in name:
        return "pack_rpplus"
    if "Royal Pass" in name:
        return "pack_rp"
    if "Бонус Пасс" in name:
        return "pack_bonuspass"
    if "VIP Імператор" in name:
        return "pack_vip_3"
    if "VIP Завойовник" in name:
        return "pack_vip_2"
    if "VIP Сквад" in name:
        return "pack_vip_1"
    if "Набір Підйом 3" in name:
        return "pack_rise_3"
    if "Набір Підйом 2" in name:
        return "pack_rise_2"
    if "Набір Підйом" in name:
        return "pack_rise_1"
    return ""


def resolve_startapp_param(raw):
    text = str(raw or "").strip()
    if text.lower().startswith("startapp="):
        text = text.split("=", 1)[1]
    text = text.strip()
    if not text:
        return {"ok": False, "kind": ""}
    lowered = text.lower()
    if lowered in STARTAPP_ROOT:
        return {"ok": True, "kind": "root", "slug": lowered}
    if text in STARTAPP_SERVICES or lowered in STARTAPP_SERVICES:
        slug = text if text in STARTAPP_SERVICES else lowered
        payload = dict(STARTAPP_SERVICES[slug])
        payload["ok"] = True
        payload["slug"] = slug
        return payload
    slug = text if text.startswith("pack_") else f"pack_{text}"
    if slug in STARTAPP_CATEGORIES:
        payload = dict(STARTAPP_CATEGORIES[slug])
        payload["ok"] = True
        payload["slug"] = slug
        return payload
    pack = STARTAPP_SLUG_TO_PACK.get(slug)
    if pack:
        kind = "tg_pack" if pack.startswith("Telegram Premium") else "pack"
        cat = ""
        if pack in VIP_PACKS:
            cat = "vip"
        elif pack in RP_PACKS:
            cat = "rpplus" if "Plus" in pack else "rp"
        elif pack in BONUS_PASS_PACKS:
            cat = "bonuspass"
        return {"ok": True, "kind": kind, "slug": slug, "pack": pack, "cat": cat}
    uc = re.fullmatch(r"pack_uc_(\d+)", slug)
    if uc:
        amount = uc.group(1)
        for name in PACK_STARTAPP_SLUGS:
            if name.startswith(f"{amount} UC"):
                return {"ok": True, "kind": "pack", "slug": slug, "pack": name, "cat": "uc"}
    return {"ok": False, "kind": "", "slug": slug}


def _configured_miniapp_url():
    getter = _ctx.get("get_miniapp_url")
    mini = ""
    if getter:
        try:
            mini = getter() or ""
        except Exception:
            mini = ""
    return str(mini or "").strip()


def telegram_startapp_link(start_param=""):
    """Channel/url buttons must open the Mini App inside Telegram, not a bare web URL."""
    param = str(start_param or "").strip() or "shop"
    bot = bot_username()
    return f"https://t.me/{bot}?startapp={urllib.parse.quote(param)}"


def miniapp_webapp_url(start_param=""):
    """HTTPS Mini App URL for private web_app buttons. Never returns a t.me link."""
    mini = _configured_miniapp_url()
    if not mini.lower().startswith("https://"):
        return ""
    param = str(start_param or "").strip()
    if not param:
        return mini
    sep = "&" if "?" in mini else "?"
    return f"{mini}{sep}startapp={urllib.parse.quote(param)}"


def miniapp_deeplink(start_param=""):
    """Backward-compatible helper: prefer HTTPS Mini App URL, else Telegram startapp link."""
    web = miniapp_webapp_url(start_param)
    if web:
        return web
    return telegram_startapp_link(start_param)


def dm_miniapp_button(text, start_param=""):
    web = miniapp_webapp_url(start_param)
    if web:
        return {"text": text, "web_app": {"url": web}}
    return {"text": text, "url": telegram_startapp_link(start_param)}


def dm_miniapp_markup(text, start_param=""):
    return {"inline_keyboard": [[dm_miniapp_button(text, start_param)]]}


def channel_buy_markup(pack=None, button_text=None, start_param=None):
    slug = str(start_param or "").strip() or (startapp_slug_for_pack(pack) if pack else "")
    url = telegram_startapp_link(slug)
    label = button_text or ("🛒 Відкрити пак" if slug else "🛒 Купити UC")
    return {"inline_keyboard": [[{"text": label, "url": url}]]}


def _is_banned_user(uid):
    fn = _ctx.get("is_banned")
    if fn:
        try:
            return bool(fn(uid))
        except Exception:
            pass
    try:
        row = _db_query_one("SELECT user_id FROM banned_users WHERE user_id=?", (uid,))
        return bool(row)
    except Exception:
        return False


def _channel_admin_error(desc):
    low = str(desc or "").lower()
    if "not enough rights" in low or "need administrator" in low or "chat not found" in low or "forbidden" in low:
        return "Бот не є адміністратором каналу. Додай бота в адміни каналу і спробуй ще раз."
    return f"Не вдалося опублікувати в канал: {desc or 'невідома помилка'}"


def _telegram_send_photo(channel, photo, caption, markup):
    custom = _ctx.get("telegram_api")
    payload = {
        "chat_id": channel,
        "photo": photo,
        "caption": caption,
    }
    if markup:
        payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    if custom:
        return custom("sendPhoto", payload)
    token = _ctx.get("bot_token") or ""
    if not token:
        return {"ok": False, "description": "missing token"}
    if isinstance(photo, (bytes, bytearray)):
        boundary = "----NezukoChannelPost"
        body = bytearray()
        fields = {
            "chat_id": str(channel),
            "caption": caption or "",
        }
        if markup:
            fields["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        for key, value in fields.items():
            body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8"))
        body.extend(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"post.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode("utf-8")
        )
        body.extend(photo)
        body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {"ok": False}
        except Exception as exc:
            return {"ok": False, "description": str(exc)}
    return _telegram_api("sendPhoto", payload)


def resolve_channel_button(button_mode, target="", button_text=""):
    mode = str(button_mode or "none").strip().lower() or "none"
    target = str(target or "").strip()
    custom_text = str(button_text or "").strip()
    if mode in ("", "none", "off", "no"):
        return {"ok": True, "mode": "none", "markup": None, "start_param": "", "button_text": ""}
    if mode in ("miniapp", "root", "shop_root"):
        label = custom_text or CHANNEL_BUTTON_DEFAULTS["miniapp"]
        return {
            "ok": True,
            "mode": "miniapp",
            "start_param": "",
            "button_text": label,
            "markup": {"inline_keyboard": [[{"text": label, "url": telegram_startapp_link("")}]]},
        }
    resolved = resolve_startapp_param(target)
    if mode in ("shop", "category", "pack"):
        if not resolved.get("ok") or resolved.get("kind") in ("service", "profile"):
            return {"ok": False, "error": "Оберіть категорію або пак магазину"}
        slug = resolved.get("slug") or target
        label = custom_text or CHANNEL_BUTTON_DEFAULTS["shop"]
        return {
            "ok": True,
            "mode": "shop",
            "start_param": slug,
            "button_text": label,
            "markup": channel_buy_markup(start_param=slug, button_text=label),
        }
    if mode in ("service", "services"):
        if not resolved.get("ok") or resolved.get("kind") not in ("service", "profile"):
            return {"ok": False, "error": "Оберіть розділ сервісів"}
        slug = resolved.get("slug") or target
        label = custom_text or CHANNEL_BUTTON_DEFAULTS["service"]
        return {
            "ok": True,
            "mode": "service",
            "start_param": slug,
            "button_text": label,
            "markup": channel_buy_markup(start_param=slug, button_text=label),
        }
    return {"ok": False, "error": "Невідомий тип кнопки"}


def publish_custom_channel_post(text, button_mode="none", target="", button_text="", photo_url="", photo_bytes=None):
    body = str(text or "").strip()
    if not body:
        return {"ok": False, "error": "Текст поста порожній"}
    photo_url = str(photo_url or "").strip()
    has_photo = bool(photo_bytes or photo_url)
    if has_photo and len(body) > 1024:
        return {"ok": False, "error": "Підпис до фото не може перевищувати 1024 символи"}
    if not has_photo and len(body) > 3500:
        return {"ok": False, "error": "Текст поста задовгий"}
    button = resolve_channel_button(button_mode, target, button_text)
    if not button.get("ok"):
        return button
    if photo_url and not re.match(r"^https?://", photo_url, re.I):
        return {"ok": False, "error": "Посилання на фото має починатися з http:// або https://"}
    channel = shop_channel_id()
    markup = button.get("markup")
    if photo_bytes or photo_url:
        api = _telegram_send_photo(channel, photo_bytes or photo_url, body, markup)
    else:
        payload = {"chat_id": channel, "text": body}
        if markup:
            payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        api = _telegram_api("sendMessage", payload)
    if not api.get("ok"):
        return {"ok": False, "error": _channel_admin_error(api.get("description"))}
    ref_id = f"custom_{int(time.time() * 1000)}"
    try:
        _db_exec(
            "INSERT OR REPLACE INTO channel_posts (kind, ref_id, posted_at) VALUES (?,?,?)",
            ("custom", ref_id, _now()),
        )
    except Exception:
        pass
    return {
        "ok": True,
        "already": False,
        "message": "Пост опубліковано в каналі",
        "channel": channel,
        "start_param": button.get("start_param") or "",
        "button_text": button.get("button_text") or "",
        "button_mode": button.get("mode") or "none",
    }


# ── Happy hour ──────────────────────────────────────────────────────────────

def get_happy_hour(now=None):
    raw = _get_setting("happy_hour", "")
    if not raw:
        return {"active": False}
    try:
        data = json.loads(raw)
    except Exception:
        return {"active": False}
    pct = max(0, min(HAPPY_HOUR_MAX_PCT, _parse_int(data.get("pct"), 0) or 0))
    ends = str(data.get("ends_at") or "")
    ends_dt = _parse_dt(ends)
    now = now or datetime.now()
    if pct <= 0 or not ends_dt or now >= ends_dt:
        return {"active": False, "pct": pct, "ends_at": ends}
    remaining = max(0, int((ends_dt - now).total_seconds()))
    return {
        "active": True,
        "pct": pct,
        "ends_at": ends,
        "started_at": str(data.get("started_at") or ""),
        "remaining_sec": remaining,
        "label": f"🔥 Щасливі години −{pct}%",
    }


def start_happy_hour(pct, hours):
    pct = _parse_int(pct, 0) or 0
    hours = _parse_float(hours, 0) or 0
    if pct < 2 or pct > HAPPY_HOUR_MAX_PCT:
        return {"ok": False, "error": "Знижка щасливих годин має бути 2–5%"}
    if hours < 0.25 or hours > 24:
        return {"ok": False, "error": "Тривалість має бути від 15 хв до 24 год"}
    ends = datetime.now() + timedelta(hours=float(hours))
    payload = {"pct": pct, "ends_at": ends.strftime("%Y-%m-%d %H:%M:%S"), "started_at": _now()}
    _set_setting("happy_hour", json.dumps(payload, ensure_ascii=False))
    invalidate = _ctx.get("invalidate_prices_cache")
    if invalidate:
        try:
            invalidate()
        except Exception:
            pass
    return {"ok": True, "happy_hour": get_happy_hour()}


def stop_happy_hour():
    _set_setting("happy_hour", "")
    invalidate = _ctx.get("invalidate_prices_cache")
    if invalidate:
        try:
            invalidate()
        except Exception:
            pass
    return {"ok": True, "happy_hour": get_happy_hour()}


def apply_happy_hour_price(pack, price):
    hh = get_happy_hour()
    if not hh.get("active") or not is_pubg_discount_pack(pack):
        return int(price or 0)
    pct = int(hh.get("pct") or 0)
    base = max(0, int(price or 0))
    if pct <= 0 or base <= 0:
        return base
    return max(1, int(base * (100 - pct) / 100))


def apply_happy_hour_map(prices):
    hh = get_happy_hour()
    if not hh.get("active"):
        return dict(prices or {})
    out = {}
    for pack, price in (prices or {}).items():
        out[pack] = apply_happy_hour_price(pack, price)
    return out


# ── VIP ─────────────────────────────────────────────────────────────────────

def get_user_vip(user_id, now=None):
    uid = _parse_int(user_id, 0) or 0
    empty = {
        "active": False,
        "tier": 0,
        "name": "",
        "expires_at": "",
        "discount_pct": 0,
        "points_pct": 0,
        "weekly_spins": 0,
        "priority": 0,
        "support_priority": 0,
        "referral_extra_pct": 0,
        "days_left": 0,
    }
    if uid <= 0:
        return empty
    try:
        row = _db_query_one("SELECT tier, expires_at, granted_at, source FROM user_vip WHERE user_id=?", (uid,))
    except Exception:
        return empty
    if not row:
        return empty
    tier = _parse_int(row[0], 0) or 0
    expires = str(row[1] or "")
    exp_dt = _parse_dt(expires)
    now = now or datetime.now()
    if tier <= 0 or not exp_dt or now >= exp_dt:
        return empty
    cfg = vip_tier_config(tier) or {}
    days_left = max(0, int((exp_dt - now).total_seconds() // 86400))
    return {
        "active": True,
        "tier": tier,
        "name": cfg.get("name") or f"VIP {tier}",
        "expires_at": expires[:16],
        "discount_pct": int(cfg.get("discount_pct") or 0),
        "points_pct": int(cfg.get("points_pct") or 0),
        "weekly_spins": int(cfg.get("weekly_spins") or 0),
        "priority": int(cfg.get("priority") or 0),
        "support_priority": int(cfg.get("support_priority") or 0),
        "referral_extra_pct": float(cfg.get("referral_extra_pct") or 0),
        "days_left": days_left,
        "granted_at": str(row[2] or "")[:16],
        "source": str(row[3] or ""),
        "icon": cfg.get("icon") or VIP_ICON_BY_TIER.get(tier, ""),
    }


def vip_badge_for_user(user_id):
    info = get_user_vip(user_id)
    if not info.get("active"):
        return ""
    return info.get("name") or ""


def load_vip_map(user_ids):
    ids = [int(u) for u in (user_ids or []) if _parse_int(u, 0)]
    if not ids:
        return {}
    placeholders = ",".join(["?"] * len(ids))
    try:
        rows = _db_query(
            f"SELECT user_id, tier, expires_at FROM user_vip WHERE user_id IN ({placeholders})",
            tuple(ids),
        )
    except Exception:
        return {}
    now = datetime.now()
    out = {}
    for uid, tier, expires in rows or []:
        exp_dt = _parse_dt(expires)
        t = _parse_int(tier, 0) or 0
        if t > 0 and exp_dt and now < exp_dt:
            cfg = vip_tier_config(t) or {}
            out[int(uid)] = {"tier": t, "name": cfg.get("name") or f"VIP {t}", "priority": int(cfg.get("priority") or 0)}
    return out


def grant_vip(user_id, tier, days=None, source="admin", order_id=""):
    uid = _parse_int(user_id, 0) or 0
    tier = _parse_int(tier, 0) or 0
    cfg = vip_tier_config(tier)
    if uid <= 0 or not cfg:
        return {"ok": False, "error": "Невірний VIP"}
    days = _parse_int(days, cfg["days"]) or cfg["days"]
    days = max(1, min(365, days))
    now = datetime.now()
    current = get_user_vip(uid, now=now)
    start = now
    if current.get("active") and int(current.get("tier") or 0) == tier:
        exp_dt = _parse_dt(current.get("expires_at"))
        if exp_dt and exp_dt > now:
            start = exp_dt
    elif current.get("active") and int(current.get("tier") or 0) > tier:
        if str(source or "") != "admin":
            return {"ok": True, "kept_higher": True, "vip": current}
    expires = (start + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    _db_exec(
        "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
        (uid, tier, expires, _now(), str(source or "admin"), str(order_id or "")),
    )
    maybe_grant_vip_weekly_spin(uid)
    maybe_issue_emperor_gift(uid)
    return {"ok": True, "vip": get_user_vip(uid)}


def revoke_vip(user_id):
    uid = _parse_int(user_id, 0) or 0
    if uid <= 0:
        return {"ok": False, "error": "Невірний користувач"}
    _db_exec("DELETE FROM user_vip WHERE user_id=?", (uid,))
    return {"ok": True, "vip": get_user_vip(uid)}


def activate_vip_for_completed_order(order_id, user_id=None, pack=None):
    order_id = str(order_id or "").strip()
    if not order_id:
        return False
    try:
        existing = _db_query_one("SELECT order_id FROM vip_order_activations WHERE order_id=?", (order_id,))
        if existing:
            return False
        row = _db_query_one("SELECT chat_id, pack, status FROM orders WHERE id=?", (order_id,))
    except Exception:
        return False
    if not row or str(row[2] or "") != "done":
        return False
    uid = _parse_int(user_id if user_id is not None else row[0], 0) or 0
    pack_name = pack or row[1]
    tier = vip_tier_for_pack(pack_name)
    if uid <= 0 or tier <= 0:
        return False
    cfg = vip_tier_config(tier) or {}
    result = grant_vip(uid, tier, days=cfg.get("days"), source="order", order_id=order_id)
    if result.get("ok"):
        try:
            _db_exec(
                "INSERT OR IGNORE INTO vip_order_activations (order_id, user_id, tier, activated_at) VALUES (?,?,?,?)",
                (order_id, uid, tier, _now()),
            )
        except Exception:
            pass
        _send_plain(uid, f"✅ {cfg.get('name') or 'VIP'} активовано до {result['vip'].get('expires_at')}. Дякуємо 🌸")
        maybe_issue_emperor_gift(uid)
        return True
    return False


def maybe_issue_emperor_gift(user_id, now=None):
    info = get_user_vip(user_id)
    cfg = vip_tier_config(info.get("tier") or 0) or {}
    if not info.get("active") or not cfg.get("monthly_gift"):
        return None
    now = now or datetime.now()
    month_key = now.strftime("%Y-%m")
    try:
        existing = _db_query_one(
            "SELECT coupon_code FROM vip_emperor_gifts WHERE user_id=? AND month_key=?",
            (user_id, month_key),
        )
        if existing:
            return existing[0]
    except Exception:
        return None
    code = f"EMP{month_key.replace('-', '')}{int(user_id) % 100000}"
    try:
        _db_exec(
            "INSERT OR IGNORE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
            (code, "discount_custom_3", 3, 1, 1, _now()),
        )
        _db_exec(
            "INSERT OR IGNORE INTO vip_emperor_gifts (user_id, month_key, coupon_code, issued_at) VALUES (?,?,?,?)",
            (user_id, month_key, code, _now()),
        )
    except Exception as exc:
        logging.warning(f"emperor gift issue failed: {exc}")
        return None
    _send_plain(
        user_id,
        f"👑 VIP Імператор: ваш щомісячний подарунковий промокод −3% для друга: {code}",
    )
    return code


def scan_emperor_gifts():
    try:
        rows = _db_query("SELECT user_id, tier, expires_at FROM user_vip WHERE tier=3")
    except Exception:
        return 0
    issued = 0
    now = datetime.now()
    for uid, _tier, expires in rows or []:
        exp = _parse_dt(expires)
        if not exp or now >= exp:
            continue
        if maybe_issue_emperor_gift(uid, now=now):
            issued += 1
    return issued


def scan_vip_weekly_spins():
    try:
        rows = _db_query("SELECT user_id, expires_at FROM user_vip")
    except Exception:
        return 0
    granted = 0
    now = datetime.now()
    for uid, expires in rows or []:
        exp = _parse_dt(expires)
        if not exp or now >= exp:
            continue
        if maybe_grant_vip_weekly_spin(uid):
            granted += 1
    return granted


def maybe_grant_vip_weekly_spin(user_id):
    info = get_user_vip(user_id)
    spins = int(info.get("weekly_spins") or 0)
    if not info.get("active") or spins <= 0:
        return 0
    week_key = datetime.now().strftime("%G-W%V")
    try:
        row = _db_query_one("SELECT week_key FROM vip_weekly_spins WHERE user_id=?", (user_id,))
        if row and str(row[0] or "") == week_key:
            return 0
        for _ in range(spins):
            _db_exec(
                "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                (user_id, "extra_spin", 1, _now()),
            )
        _db_exec(
            "INSERT OR REPLACE INTO vip_weekly_spins (user_id, week_key, granted_at) VALUES (?,?,?)",
            (user_id, week_key, _now()),
        )
        return spins
    except Exception as exc:
        logging.warning(f"vip weekly spin failed: {exc}")
        return 0


def apply_percent_discount(price, pct):
    """Apply a percentage discount once and floor to whole UAH."""
    base = max(0, int(price or 0))
    pct = max(0, int(pct or 0))
    if base <= 0:
        return 0
    if pct <= 0:
        return base
    return max(1, (base * (100 - pct)) // 100)


def stacked_discount_pct(*parts):
    total = 0
    for part in parts:
        try:
            total += max(0, int(part or 0))
        except (TypeError, ValueError):
            continue
    return total


def vip_discount_pct_for_pack(user_id, pack):
    info = get_user_vip(user_id)
    pct = int(info.get("discount_pct") or 0)
    if not info.get("active") or pct <= 0 or not is_pubg_discount_pack(pack):
        return 0
    return pct


def apply_vip_discount(user_id, pack, price):
    pct = vip_discount_pct_for_pack(user_id, pack)
    base = max(0, int(price or 0))
    if pct <= 0 or base <= 0:
        return base, 0
    return apply_percent_discount(base, pct), pct


def invalidate_settings_derived_caches():
    with _vip_catalog_lock:
        _vip_catalog_cache["payload"] = None
        _vip_catalog_cache["at"] = 0.0
    with _leaderboard_lock:
        _leaderboard_cache["payload"] = None
        _leaderboard_cache["rows"] = None
        _leaderboard_cache["vip_map"] = None
        _leaderboard_cache["at"] = 0.0
    _fulfillment_cache["payload"] = None


def vip_public_catalog():
    now = time.time()
    with _vip_catalog_lock:
        cached = _vip_catalog_cache.get("payload")
        if cached is not None and (now - float(_vip_catalog_cache.get("at") or 0)) < VIP_CATALOG_TTL_SEC:
            return json.loads(json.dumps(cached))
    items = []
    price_fn = _ctx.get("get_effective_price")
    for tier, pack in VIP_PACK_BY_TIER.items():
        cfg = vip_tier_config(tier) or {}
        price = cfg.get("price") or VIP_PACKS.get(pack) or 0
        if price_fn:
            try:
                price = int(price_fn(pack) or price)
            except Exception:
                pass
        items.append({
            "tier": tier,
            "pack": pack,
            "name": cfg.get("name"),
            "price": int(price),
            "days": cfg.get("days"),
            "discount_pct": cfg.get("discount_pct"),
            "points_pct": cfg.get("points_pct"),
            "weekly_spins": cfg.get("weekly_spins"),
            "referral_extra_pct": cfg.get("referral_extra_pct"),
            "icon": cfg.get("icon") or VIP_ICON_BY_TIER.get(tier),
            "title": cfg.get("title") or cfg.get("name"),
            "summary": cfg.get("summary") or "",
            "presentation": vip_tier_presentation(cfg),
            "perks": vip_perk_lines(cfg),
        })
    with _vip_catalog_lock:
        _vip_catalog_cache["payload"] = items
        _vip_catalog_cache["at"] = time.time()
    return json.loads(json.dumps(items))


def vip_program_intro():
    return (
        "VIP-програма Nezuko UC Shop — офіційна система лояльності для постійних клієнтів. "
        "Статус оформлюється як звичайне замовлення, активується після підтвердження оплати "
        "та діє протягом обраного строку. Усі знижки застосовуються автоматично в кошику."
    )


def vip_program_terms():
    return [
        "Строк дії статусу становить 30 календарних днів з моменту підтвердження оплати адміністратором або автоматичною видачею.",
        "Персональна знижка VIP застосовується автоматично в кошику та під час оформлення замовлення на паки UC і PUBG-послуги.",
        "Перехід на вищий рівень можливий у будь-який момент: після підтвердження оплати нового тарифу активується вищий статус на повний строк.",
        "Кешбек нараховується балами в межах чинного ліміту програми балів і не є грошовою виплатою.",
        "З питань активації, продовження або зміни рівня звертайтеся до підтримки @Manager_Nezuko.",
    ]


def vip_tier_presentation(cfg):
    cfg = cfg or {}
    tier = int(cfg.get("tier") or 0)
    days = int(cfg.get("days") or 30)
    price = int(cfg.get("price") or 0)
    if tier == 1:
        return (
            f"{cfg.get('summary')} Вартість — {price} грн, строк дії — {days} днів. "
            "Привілеї рівня: іменний статус-бейдж у профілі та таблиці лідерів; "
            "пріоритетна черга обробки замовлень; підвищений кешбек "
            f"+{cfg.get('points_pct')}% балами з кожної оплаченої покупки; "
            f"+{cfg.get('weekly_spins')} додатковий безкоштовний спін рулетки щотижня."
        )
    if tier == 2:
        return (
            f"{cfg.get('summary')} Вартість — {price} грн, строк дії — {days} днів. "
            "Включає всі переваги «VIP Сквад», а також постійну персональну знижку "
            f"−{cfg.get('discount_pct')}% на всі паки UC та PUBG-послуги, високий пріоритет виконання замовлень, "
            f"+{cfg.get('points_pct')}% кешбеку балами, підвищену реферальну винагороду "
            f"(+{cfg.get('referral_extra_pct')}% до частки з маржі друзів) та "
            f"+{cfg.get('weekly_spins')} безкоштовні спіни щотижня."
        )
    return (
        f"{cfg.get('summary')} Вартість — {price} грн, строк дії — {days} днів. "
        "Включає максимальний пріоритет видачі замовлень та обробки звернень у підтримці, "
        f"постійну персональну знижку −{cfg.get('discount_pct')}% на всі паки UC та PUBG-послуги, "
        f"+{cfg.get('points_pct')}% кешбеку балами, +{cfg.get('weekly_spins')} безкоштовні спіни щотижня "
        "та 1 персональний подарунковий промокод −3% для друга раз на місяць."
    )


def vip_perk_lines(cfg):
    cfg = cfg or {}
    lines = [
        f"Іменний статус-бейдж «{cfg.get('name')}» у профілі та таблиці лідерів",
        "Пріоритетна черга обробки замовлень",
    ]
    if cfg.get("discount_pct"):
        lines.append(f"Постійна персональна знижка −{cfg['discount_pct']}% на всі паки UC та PUBG-послуги")
    if cfg.get("points_pct"):
        lines.append(f"Підвищений кешбек +{cfg['points_pct']}% балами з кожної оплаченої покупки")
    if cfg.get("weekly_spins"):
        lines.append(f"+{cfg['weekly_spins']} безкоштовн{'ий спін' if int(cfg['weekly_spins']) == 1 else 'і спіни'} рулетки щотижня")
    if cfg.get("referral_extra_pct"):
        lines.append(f"Підвищена реферальна винагорода (+{cfg['referral_extra_pct']}% до частки з маржі друзів)")
    if cfg.get("support_priority"):
        lines.append("Максимальний пріоритет обробки звернень у підтримці")
    if cfg.get("monthly_gift"):
        lines.append("1 персональний подарунковий промокод −3% для друга раз на місяць")
    return lines


# ── Clan bulk discount ──────────────────────────────────────────────────────

def clan_discount_quote(item_count, subtotal):
    enabled = _get_setting("clan_discount_enabled", "1") != "0"
    pct = max(0, min(CLAN_MAX_PCT, _parse_int(_get_setting("clan_discount_pct", "3"), 3) or 0))
    min_items = max(2, _parse_int(_get_setting("clan_min_items", "3"), 3) or 3)
    min_uah = max(1, _parse_int(_get_setting("clan_min_uah", "1500"), 1500) or 1500)
    count = max(0, int(item_count or 0))
    total = max(0, int(subtotal or 0))
    # Clan discount is a mix-order perk (2+ packs). Single packs never qualify,
    # even when the pack price is above clan_min_uah.
    reached = enabled and pct > 0 and count >= 2 and (count >= min_items or total >= min_uah)
    if reached and total:
        final_price = max(1, int(total * (100 - pct) / 100))
        discount_uah = max(0, total - final_price)
    else:
        discount_uah = 0
        final_price = total
    if not enabled or pct <= 0:
        hint = ""
    elif reached:
        hint = f"Клан-закупка: −{pct}% застосовано"
    elif count < 2:
        hint = f"Клан-знижка діє для мікс-замовлень: додай ще паки або набери {min_uah} грн у міксі −{pct}%"
    elif count < min_items and total < min_uah:
        need_uah = max(0, min_uah - total)
        need_items = max(0, min_items - count)
        hint = f"Додай ще {need_items} поз. або на {need_uah} грн для знижки клану −{pct}%"
    else:
        hint = f"Додай ще на {max(0, min_uah - total)} грн для знижки клану −{pct}%"
    return {
        "enabled": enabled,
        "pct": pct if reached else 0,
        "configured_pct": pct,
        "min_items": min_items,
        "min_uah": min_uah,
        "reached": reached,
        "discount_uah": discount_uah,
        "final_price": final_price,
        "hint": hint,
        "item_count": count,
        "subtotal": total,
    }


def apply_clan_discount(item_count, subtotal):
    quote = clan_discount_quote(item_count, subtotal)
    return quote["final_price"] if quote.get("reached") else max(0, int(subtotal or 0)), quote


# ── Order pricing ───────────────────────────────────────────────────────────

def quote_pubg_order(user_id, packs, user_discount_pct=0, apply_vip=True):
    packs = [str(p) for p in (packs or []) if p]
    price_fn = _ctx.get("get_effective_price")
    if not packs or not price_fn:
        return {"ok": False, "error": "Немає паків"}
    if len(packs) >= 2:
        for pack in packs:
            if is_vip_pack(pack) or not re.match(r"^\d+\s*UC\b", pack):
                return {
                    "ok": False,
                    "error": "У мікс можна додавати лише UC-паки. VIP та інші товари недоступні в міксі.",
                }
    priced = []
    vip_pct = 0
    discount_pct = 0
    bonus_pct = max(0, int(user_discount_pct or 0))
    use_vip = bool(apply_vip)
    for idx, pack in enumerate(packs):
        base = int(price_fn(pack) or 0)
        pack_vip_pct = vip_discount_pct_for_pack(user_id, pack) if use_vip else 0
        if pack_vip_pct:
            vip_pct = pack_vip_pct
        pack_bonus_pct = bonus_pct if idx == 0 else 0
        combined = stacked_discount_pct(pack_vip_pct, pack_bonus_pct)
        if idx == 0:
            discount_pct = combined
        priced.append(apply_percent_discount(base, combined) if combined else base)
    subtotal = sum(priced)
    final_price, clan = apply_clan_discount(len(packs), subtotal)
    return {
        "ok": True,
        "subtotal": subtotal,
        "final_price": final_price,
        "vip_pct": vip_pct,
        "discount_pct": discount_pct,
        "clan": clan,
        "item_count": len(packs),
    }


# ── UTM ─────────────────────────────────────────────────────────────────────

def sanitize_source(raw):
    text = str(raw or "").strip()
    if text.lower().startswith("src_"):
        text = text[4:]
    text = re.sub(r"[^A-Za-z0-9_]", "", text)[:32]
    if not text or not SRC_RE.fullmatch(text):
        return ""
    return text


def record_acquisition_source(user_id, start_arg, is_new_user=False):
    uid = _parse_int(user_id, 0) or 0
    source = sanitize_source(start_arg)
    if uid <= 0 or not source:
        return False
    try:
        row = _db_query_one(
            "SELECT acquisition_source, first_seen FROM user_profile WHERE user_id=?",
            (uid,),
        )
    except Exception:
        row = None
    existing = str((row[0] if row else "") or "").strip()
    if existing:
        return False
    if row and not is_new_user:
        first_seen = _parse_dt(row[1] if row else "")
        if first_seen and (datetime.now() - first_seen).total_seconds() > 120:
            return False
    try:
        _db_exec(
            "UPDATE user_profile SET acquisition_source=?, acquisition_at=? WHERE user_id=?",
            (source, _now(), uid),
        )
        return True
    except Exception as exc:
        logging.warning(f"utm save failed: {exc}")
        return False


def utm_admin_stats():
    sql = f"""
        SELECT COALESCE(NULLIF(p.acquisition_source, ''), 'organic') AS source,
               COUNT(DISTINCT p.user_id) AS signups,
               COUNT(DISTINCT CASE WHEN o.status='done' THEN o.chat_id END) AS paying_users,
               COALESCE(SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END), 0) AS orders,
               COALESCE(SUM(CASE WHEN o.status='done' THEN {sql_amount_int('o.amount')} ELSE 0 END), 0) AS revenue
        FROM user_profile p
        LEFT JOIN orders o ON o.chat_id = p.user_id
        GROUP BY COALESCE(NULLIF(p.acquisition_source, ''), 'organic')
        ORDER BY revenue DESC, signups DESC
    """
    try:
        rows = _db_query(sql)
    except Exception as exc:
        logging.warning(f"utm stats failed: {exc}")
        return {"ok": False, "error": "Не вдалося зібрати джерела", "sources": []}
    sources = []
    for row in rows or []:
        sources.append({
            "source": row[0] or "organic",
            "signups": int(row[1] or 0),
            "paying_users": int(row[2] or 0),
            "orders": int(row[3] or 0),
            "revenue_uah": int(row[4] or 0),
        })
    return {"ok": True, "sources": sources}


# ── Fulfillment badge ───────────────────────────────────────────────────────

def get_fulfillment_badge(now=None):
    cached = _fulfillment_cache.get("payload")
    if cached is not None and (time.time() - float(_fulfillment_cache.get("at") or 0)) < FULFILLMENT_TTL_SEC:
        return cached
    now = now or datetime.now()
    cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    minutes = []
    try:
        rows = _db_query(
            "SELECT created_at, completed_at FROM orders WHERE status='done' AND completed_at IS NOT NULL AND completed_at >= ? ORDER BY completed_at DESC LIMIT 50",
            (cutoff,),
        )
        if not rows or len(rows) < 3:
            rows = _db_query(
                "SELECT created_at, completed_at FROM orders WHERE status='done' AND completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 20"
            )
        for created_at, completed_at in rows or []:
            start = _parse_dt(created_at)
            end = _parse_dt(completed_at)
            if not start or not end or end < start:
                continue
            minutes.append(max(1, int(round((end - start).total_seconds() / 60.0))))
    except Exception as exc:
        logging.warning(f"fulfillment badge failed: {exc}")
        minutes = []
    payload = {"ok": True, "show": False, "avg_minutes": None, "sample": len(minutes), "label": ""}
    if len(minutes) >= 3:
        avg = max(1, int(round(sum(minutes) / float(len(minutes)))))
        payload.update({
            "show": True,
            "avg_minutes": avg,
            "label": f"⚡ Середня видача: ~{avg} хв",
        })
    _fulfillment_cache["payload"] = payload
    _fulfillment_cache["at"] = time.time()
    return payload


# ── Leaderboard ─────────────────────────────────────────────────────────────

def _month_bounds(month_key=None, now=None):
    now = now or datetime.now()
    if month_key:
        start = datetime.strptime(month_key + "-01", "%Y-%m-%d")
    else:
        start = datetime(now.year, now.month, 1)
        month_key = start.strftime("%Y-%m")
    if start.month == 12:
        end = datetime(start.year + 1, 1, 1)
    else:
        end = datetime(start.year, start.month + 1, 1)
    return month_key, start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def _mask_buyer(username, user_id):
    name = str(username or "").strip().lstrip("@")
    if name:
        if len(name) <= 2:
            return name[0] + "*"
        return name[0] + "***" + name[-1]
    text = str(user_id or "")
    if len(text) <= 3:
        return "гравець"
    return f"id***{text[-2:]}"


def monthly_leaderboard(viewer_id=None, month_key=None):
    month_key, start, end = _month_bounds(month_key)
    now = time.time()
    rows = None
    vip_map = None
    with _leaderboard_lock:
        cache_ok = (
            _leaderboard_cache.get("rows") is not None
            and _leaderboard_cache.get("month") == month_key
            and (now - float(_leaderboard_cache.get("at") or 0)) < LEADERBOARD_TTL_SEC
        )
        if cache_ok:
            rows = list(_leaderboard_cache.get("rows") or [])
            vip_map = dict(_leaderboard_cache.get("vip_map") or {})
    if rows is None:
        sql = f"""
            SELECT o.chat_id,
                   MAX(o.user) AS username,
                   COUNT(*) AS orders,
                   COALESCE(SUM({sql_amount_int('o.amount')}), 0) AS spent
            FROM orders o
            WHERE o.status='done'
              AND COALESCE(o.completed_at, o.created_at) >= ?
              AND COALESCE(o.completed_at, o.created_at) < ?
            GROUP BY o.chat_id
            ORDER BY spent DESC, orders DESC
            LIMIT 50
        """
        try:
            rows = _db_query(sql, (start, end)) or []
        except Exception as exc:
            logging.warning(f"leaderboard query failed: {exc}")
            rows = []
        vip_map = load_vip_map([row[0] for row in (rows or [])[:5]])
        with _leaderboard_lock:
            _leaderboard_cache.update({
                "at": time.time(),
                "month": month_key,
                "rows": list(rows or []),
                "vip_map": dict(vip_map or {}),
                "payload": None,
            })
    ranked = []
    viewer_rank = None
    viewer_spent = 0
    viewer_orders = 0
    vid = _parse_int(viewer_id, 0) or 0
    for idx, row in enumerate(rows or [], start=1):
        uid = _parse_int(row[0], 0) or 0
        vip = (vip_map or {}).get(uid) or {}
        item = {
            "rank": idx,
            "name": _mask_buyer(row[1], uid),
            "orders": int(row[2] or 0),
            "spent": int(row[3] or 0),
            "vip_badge": vip.get("name") or "",
            "vip_icon": VIP_ICON_BY_TIER.get(int(vip.get("tier") or 0), ""),
        }
        if idx <= 5:
            ranked.append(item)
        if vid and uid == vid:
            viewer_rank = idx
            viewer_spent = item["spent"]
            viewer_orders = item["orders"]
    payload = {
        "ok": True,
        "month": month_key,
        "top": ranked,
        "viewer": {
            "rank": viewer_rank,
            "spent": viewer_spent,
            "orders": viewer_orders,
        } if vid else None,
        "reward_text": "Топ-3 місяця: статус і одноразовий купон −5%. Без грошових призів.",
    }
    if not viewer_id:
        with _leaderboard_lock:
            _leaderboard_cache["payload"] = payload
    return payload


def issue_monthly_top_coupons(month_key=None, admin_id=0):
    now = datetime.now()
    if not month_key:
        first = datetime(now.year, now.month, 1)
        prev = first - timedelta(days=1)
        month_key = prev.strftime("%Y-%m")
    board = monthly_leaderboard(month_key=month_key)
    # Re-query top 3 with ids
    _, start, end = _month_bounds(month_key)
    try:
        rows = _db_query(
            f"""
            SELECT chat_id, COALESCE(SUM({sql_amount_int('amount')}), 0) AS spent
            FROM orders
            WHERE status='done'
              AND COALESCE(completed_at, created_at) >= ?
              AND COALESCE(completed_at, created_at) < ?
            GROUP BY chat_id
            ORDER BY spent DESC
            LIMIT 3
            """,
            (start, end),
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    issued = []
    for rank, row in enumerate(rows or [], start=1):
        uid = _parse_int(row[0], 0) or 0
        if uid <= 0:
            continue
        existing = _db_query_one(
            "SELECT coupon_code FROM monthly_leaderboard_rewards WHERE month_key=? AND user_id=?",
            (month_key, uid),
        )
        if existing:
            issued.append({"user_id": uid, "rank": rank, "coupon": existing[0], "already": True})
            continue
        code = f"TOP{rank}{month_key.replace('-', '')}{uid % 10000}"
        try:
            _db_exec(
                "INSERT OR IGNORE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
                (code, "discount_custom_5", 5, 1, 1, _now()),
            )
            _db_exec(
                "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at, min_uc, max_uc) VALUES (?,?,?,0,?,?,?)",
                (uid, "discount_custom_5", 5, _now(), 0, 0),
            )
        except Exception:
            try:
                _db_exec(
                    "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
                    (uid, "discount_small_5", 5, _now()),
                )
            except Exception as exc:
                logging.warning(f"leaderboard coupon failed: {exc}")
                continue
        _db_exec(
            "INSERT OR REPLACE INTO monthly_leaderboard_rewards (month_key, user_id, rank, coupon_code, issued_at) VALUES (?,?,?,?,?)",
            (month_key, uid, rank, code, _now()),
        )
        _send_plain(uid, f"🏆 Ти в топ-{rank} покупців за {month_key}! Твій купон −5%: {code}")
        issued.append({"user_id": uid, "rank": rank, "coupon": code, "already": False})
    return {"ok": True, "month": month_key, "issued": issued, "admin_id": admin_id, "preview": board.get("top")}


# ── Channel gate / posts ────────────────────────────────────────────────────

def _telegram_api(method, payload):
    custom = _ctx.get("telegram_api")
    if custom:
        return custom(method, payload)
    token = _ctx.get("bot_token") or ""
    if not token:
        return {"ok": False, "description": "missing token"}
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw) if raw else {"ok": False}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"ok": False, "description": str(exc)}
        parsed.setdefault("ok", False)
        return parsed
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


def check_channel_subscription(user_id):
    enabled = _get_setting("channel_gate_enabled", "0") == "1"
    channel = shop_channel_id()
    result = {
        "ok": True,
        "required": enabled,
        "subscribed": True,
        "fail_open": False,
        "channel": channel,
        "channel_url": f"https://t.me/{channel.lstrip('@')}" if channel.startswith("@") else "",
        "message": "",
    }
    if not enabled:
        return result
    uid = _parse_int(user_id, 0) or 0
    cache_key = (uid, channel)
    cached = _channel_member_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < 20:
        return cached[1]
    api = _telegram_api("getChatMember", {"chat_id": channel, "user_id": uid})
    if not api.get("ok"):
        desc = str(api.get("description") or "").lower()
        result.update({
            "subscribed": True,
            "fail_open": True,
            "message": "Перевірка підписки тимчасово недоступна — крутити можна.",
        })
        logging.warning(f"channel gate fail-open: {desc}")
        _channel_member_cache[cache_key] = (time.time(), result)
        return result
    status = str(((api.get("result") or {}).get("status") or "")).lower()
    subscribed = status in CHANNEL_MEMBER_OK
    result["subscribed"] = subscribed
    if not subscribed:
        result["message"] = "Щоб крутити безкоштовне колесо, підпишись на канал магазину."
    _channel_member_cache[cache_key] = (time.time(), result)
    return result


def channel_gate_block_payload(user_id):
    check = check_channel_subscription(user_id)
    if not check.get("required") or check.get("subscribed"):
        return None
    return {
        "ok": False,
        "error": check.get("message") or "Потрібна підписка на канал",
        "need_subscribe": True,
        "channel": check.get("channel"),
        "channel_url": check.get("channel_url"),
        "subscribe_label": "Підписатися на канал",
        "check_label": "✅ Перевірити підписку",
    }


def _anonymize_pack(pack):
    text = str(pack or "")
    text = re.sub(r"\s*-\s*\d+\s*грн\s*$", "", text).strip()
    return text or "замовлення"


def publish_channel_post(kind, ref_id, text, pack=None, button_text=None):
    kind = str(kind or "order")
    ref_id = str(ref_id or "")
    existing = None
    try:
        existing = _db_query_one("SELECT posted_at FROM channel_posts WHERE kind=? AND ref_id=?", (kind, ref_id))
    except Exception:
        existing = None
    if existing:
        return {"ok": True, "already": True, "message": "Вже опубліковано в каналі"}
    channel = shop_channel_id()
    markup = channel_buy_markup(pack, button_text=button_text)
    api = _telegram_api("sendMessage", {
        "chat_id": channel,
        "text": text,
        "reply_markup": json.dumps(markup, ensure_ascii=False),
    })
    if not api.get("ok"):
        desc = str(api.get("description") or "невідома помилка")
        low = desc.lower()
        if "not enough rights" in low or "need administrator" in low or "chat not found" in low or "forbidden" in low:
            return {
                "ok": False,
                "error": "Бот не є адміністратором каналу. Додай бота в адміни @NezukoUCShop і спробуй ще раз.",
            }
        return {"ok": False, "error": f"Не вдалося опублікувати в канал: {desc}"}
    try:
        _db_exec(
            "INSERT OR REPLACE INTO channel_posts (kind, ref_id, posted_at) VALUES (?,?,?)",
            (kind, ref_id, _now()),
        )
    except Exception:
        pass
    return {"ok": True, "already": False, "message": "Опубліковано в каналі"}


def publish_completed_order(order_id):
    row = _db_query_one("SELECT pack, amount, status FROM orders WHERE id=?", (str(order_id),))
    if not row:
        return {"ok": False, "error": "Замовлення не знайдено"}
    if str(row[2] or "") != "done":
        return {"ok": False, "error": "Спочатку виконай замовлення"}
    raw_pack = row[0]
    pack = _anonymize_pack(raw_pack)
    text = (
        "✅ Замовлення виконано!\n\n"
        f"🎁 {pack}\n"
        "⚡ Швидка видача в Nezuko UC Shop\n"
        "Натисни кнопку нижче, щоб купити UC 🌸"
    )
    return publish_channel_post("order", str(order_id), text, pack=raw_pack)


def publish_five_star_review(order_id, review_text=""):
    snippet = str(review_text or "").strip()
    snippet = re.sub(r"\(#.*?\)", "", snippet).strip()
    if len(snippet) > 180:
        snippet = snippet[:177] + "..."
    text = "⭐️⭐️⭐️⭐️⭐️ Новий відгук!\n\n"
    if snippet:
        text += f"«{snippet}»\n\n"
    text += "Дякуємо, що обираєте Nezuko UC Shop 🌸"
    return publish_channel_post("review", str(order_id or snippet[:24] or "review"), text)


def maybe_offer_review_channel_post(order_id, rating, review_text=""):
    if int(rating or 0) != 5:
        return None
    owner = _parse_int(_ctx.get("owner_id"), 0) or 0
    if owner <= 0:
        return None
    markup = {
        "inline_keyboard": [[{"text": "📢 В канал", "callback_data": f"chpost_review:{order_id}"}]]
    }
    _send_markup(owner, f"⭐️ Новий відгук 5/5 за замовлення #{order_id}. Опублікувати в канал?", markup)
    return True


# ── Share / completion extras ───────────────────────────────────────────────

def share_markup(user_id):
    link = referral_link(user_id)
    btn = "📣 Поділитися з кланом"
    text = (
        "Закупляю UC в Nezuko UC Shop — швидко і зручно 🌸\n"
        f"Заходь за моїм посиланням: {link}"
    )
    try:
        import i18n as _i18n
        btn = _i18n.tu(user_id, "share_clan")
        text = _i18n.tu(user_id, "share_text", link=link)
    except Exception:
        pass
    url = "https://t.me/share/url?" + urllib.parse.urlencode({"url": link, "text": text})
    return {
        "inline_keyboard": [[{"text": btn, "url": url}]]
    }


def send_share_notice(user_id, order_id):
    uid = _parse_int(user_id, 0) or 0
    order_id = str(order_id or "")
    if uid <= 0 or not order_id:
        return False
    try:
        existing = _db_query_one("SELECT order_id FROM order_share_notices WHERE order_id=?", (order_id,))
        if existing:
            return False
    except Exception:
        pass
    notice = "📣 Поділись магазином із кланом — друг отримає зручний лінк, а ти підтримаєш шоп 🌸"
    try:
        import i18n as _i18n
        notice = _i18n.tu(uid, "share_notice")
    except Exception:
        pass
    _send_markup(uid, notice, share_markup(uid))
    try:
        _db_exec(
            "INSERT OR IGNORE INTO order_share_notices (order_id, user_id, sent_at) VALUES (?,?,?)",
            (order_id, uid, _now()),
        )
    except Exception:
        pass
    return True


def on_order_completed(order_id, user_id, amount=0, pack=None, send_share=True):
    activate_vip_for_completed_order(order_id, user_id=user_id, pack=pack)
    award_vip_bonus_points(order_id, user_id, amount, pack)
    maybe_grant_vip_weekly_spin(user_id)
    if send_share:
        send_share_notice(user_id, order_id)
    invalidate_settings_derived_caches()
    inv = _ctx.get("invalidate_read_caches")
    if inv:
        try:
            inv(user_id)
        except Exception:
            pass
    return True


def award_vip_bonus_points(order_id, user_id, amount, pack=None):
    info = get_user_vip(user_id)
    pct = int(info.get("points_pct") or 0)
    if not info.get("active") or pct <= 0:
        return 0
    if is_vip_pack(pack):
        return 0
    try:
        amt = int(float(amount or 0))
    except (TypeError, ValueError):
        amt = 0
    if amt <= 0:
        return 0
    points_per_uah = 10
    getter = _ctx.get("growth_settings")
    if getter:
        try:
            points_per_uah = int((getter() or {}).get("points_per_uah") or 10)
        except Exception:
            points_per_uah = 10
    bonus = max(0, int(amt * pct * max(1, points_per_uah) / 100.0))
    cap_pct = 15
    if getter:
        try:
            cap_pct = int((getter() or {}).get("points_discount_cap_pct") or 15)
        except Exception:
            cap_pct = 15
    max_bonus = max(0, int(amt * cap_pct / 100.0) * max(1, points_per_uah))
    bonus = min(bonus, max_bonus)
    if bonus <= 0:
        return 0
    marker = f"vip_points:{order_id}"
    try:
        already = _db_query_one(
            "SELECT id FROM user_points_tx WHERE user_id=? AND reason=? LIMIT 1",
            (user_id, marker),
        )
        if already:
            return 0
    except Exception:
        pass
    add_points = _ctx.get("add_points")
    if add_points:
        add_points(user_id, bonus, marker)
    return bonus


def scan_completed_shop_plus(limit=40):
    try:
        rows = _db_query(
            "SELECT id, chat_id, amount, pack FROM orders WHERE status='done' ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        )
    except Exception:
        return 0
    n = 0
    for order_id, chat_id, amount, pack in rows or []:
        try:
            activated = _db_query_one("SELECT order_id FROM vip_order_activations WHERE order_id=?", (order_id,))
            shared = _db_query_one("SELECT order_id FROM order_share_notices WHERE order_id=?", (order_id,))
            if activated and shared:
                continue
            on_order_completed(order_id, chat_id, amount, pack, send_share=not bool(shared))
            n += 1
        except Exception as exc:
            logging.warning(f"shop_plus completion scan: {exc}")
    return n


# ── Prime renewal ───────────────────────────────────────────────────────────

def _prime_duration_months(pack):
    text = str(pack or "")
    if "Prime" not in text:
        return 0
    if "12" in text:
        return 12
    if "6" in text:
        return 6
    if "3" in text:
        return 3
    if "1" in text:
        return 1
    return 0


def send_prime_renewal_reminders(now=None):
    now = now or datetime.now()
    try:
        rows = _db_query(
            "SELECT id, chat_id, pack, completed_at, created_at FROM orders WHERE status='done' AND pack LIKE '%Prime%'"
        )
    except Exception as exc:
        logging.warning(f"prime reminder scan failed: {exc}")
        return {"ok": False, "sent": 0}
    sent = 0
    mini = ""
    getter = _ctx.get("get_miniapp_url")
    if getter:
        try:
            mini = getter() or ""
        except Exception:
            mini = ""
    for order_id, chat_id, pack, completed_at, created_at in rows or []:
        months = _prime_duration_months(pack)
        remind_after = PRIME_REMINDER_DAYS.get(months)
        if not remind_after:
            continue
        uid = _parse_int(chat_id, 0) or 0
        stamp = completed_at or created_at
        done_dt = _parse_dt(stamp)
        if uid <= 0 or not done_dt:
            continue
        age_days = (now - done_dt).total_seconds() / 86400.0
        if age_days < remind_after or age_days > remind_after + 3:
            continue
        try:
            already = _db_query_one("SELECT order_id FROM prime_renewal_reminders WHERE order_id=?", (order_id,))
            if already:
                continue
        except Exception:
            continue
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "prime_renew")
            markup = dm_miniapp_markup(_i18n.tu(uid, "prime_renew_btn"), "pack_prime")
        except Exception:
            text = "Твій Prime закінчується через 2 дні — продовжити в 1 клік?"
            markup = dm_miniapp_markup("👑 Продовжити Prime", "pack_prime")
        _send_markup(uid, text, markup)
        try:
            _db_exec(
                "INSERT OR IGNORE INTO prime_renewal_reminders (order_id, user_id, sent_at) VALUES (?,?,?)",
                (order_id, uid, now.strftime("%Y-%m-%d %H:%M:%S")),
            )
        except Exception:
            pass
        sent += 1
    return {"ok": True, "sent": sent}


def _premium_duration_months(pack):
    text = str(pack or "")
    if "Telegram Premium" not in text:
        return 0
    if "12" in text:
        return 12
    if "6" in text:
        return 6
    if "3" in text:
        return 3
    return 0


PREMIUM_TERM_DAYS = {3: 90, 6: 180, 12: 365}


def send_vip_renewal_reminders(now=None):
    now = now or datetime.now()
    try:
        rows = _db_query("SELECT user_id, tier, expires_at FROM user_vip")
    except Exception as exc:
        logging.warning(f"vip reminder scan failed: {exc}")
        return {"ok": False, "sent": 0}
    sent = 0
    mini = ""
    getter = _ctx.get("get_miniapp_url")
    if getter:
        try:
            mini = getter() or ""
        except Exception:
            mini = ""
    for user_id, tier, expires_at in rows or []:
        uid = _parse_int(user_id, 0) or 0
        exp_dt = _parse_dt(expires_at)
        if uid <= 0 or not exp_dt:
            continue
        if _is_banned_user(uid):
            continue
        remaining_days = (exp_dt - now).total_seconds() / 86400.0
        if remaining_days < 2 or remaining_days > 3:
            continue
        expires_key = str(expires_at or "")
        try:
            already = _db_query_one(
                "SELECT user_id FROM vip_renewal_reminders WHERE user_id=? AND expires_at=?",
                (uid, expires_key),
            )
            if already:
                continue
        except Exception:
            continue
        cfg = vip_tier_config(tier) or {}
        name = cfg.get("name") or "VIP"
        try:
            import i18n as _i18n
            text = _i18n.tu(uid, "vip_renew", name=name)
            markup = dm_miniapp_markup(_i18n.tu(uid, "vip_renew_btn"), "pack_vip")
        except Exception:
            text = (
                f"Твій {name} закінчується через 2–3 дні.\n"
                "Продовж доступ в 1 клік і збережи знижки та пріоритетну видачу 🌸"
            )
            markup = dm_miniapp_markup("👑 Продовжити VIP", "pack_vip")
        delivered = _send_markup(uid, text, markup)
        if not delivered:
            time.sleep(0.05)
            continue
        try:
            _db_exec(
                "INSERT OR IGNORE INTO vip_renewal_reminders (user_id, expires_at, sent_at) VALUES (?,?,?)",
                (uid, expires_key, now.strftime("%Y-%m-%d %H:%M:%S")),
            )
        except Exception:
            pass
        sent += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent}


def send_premium_renewal_reminders(now=None):
    now = now or datetime.now()
    try:
        rows = _db_query(
            "SELECT id, chat_id, pack, completed_at, created_at FROM orders "
            "WHERE status='done' AND pack LIKE '%Telegram Premium%'"
        )
    except Exception as exc:
        logging.warning(f"premium reminder scan failed: {exc}")
        return {"ok": False, "sent": 0}
    sent = 0
    mini = ""
    getter = _ctx.get("get_miniapp_url")
    if getter:
        try:
            mini = getter() or ""
        except Exception:
            mini = ""
    for order_id, chat_id, pack, completed_at, created_at in rows or []:
        months = _premium_duration_months(pack)
        term_days = PREMIUM_TERM_DAYS.get(months)
        if not term_days:
            continue
        uid = _parse_int(chat_id, 0) or 0
        stamp = completed_at or created_at
        done_dt = _parse_dt(stamp)
        if uid <= 0 or not done_dt:
            continue
        if _is_banned_user(uid):
            continue
        age_days = (now - done_dt).total_seconds() / 86400.0
        remaining = term_days - age_days
        if remaining < 2 or remaining > 3:
            continue
        try:
            already = _db_query_one(
                "SELECT order_id FROM premium_renewal_reminders WHERE order_id=?",
                (order_id,),
            )
            if already:
                continue
        except Exception:
            continue
        slug = startapp_slug_for_pack(pack) or "pack_premium"
        try:
            import i18n as _i18n
            markup = dm_miniapp_markup(_i18n.tu(uid, "premium_renew_btn"), slug)
            text = _i18n.tu(uid, "premium_renew", months=months)
        except Exception:
            markup = dm_miniapp_markup("💎 Продовжити Premium", slug)
            text = (
                f"Твій Telegram Premium на {months} міс. закінчується через 2–3 дні.\n"
                "Продовжити підписку в 1 клік у магазині Nezuko 🌸"
            )
        delivered = _send_markup(uid, text, markup)
        if not delivered:
            time.sleep(0.05)
            continue
        try:
            _db_exec(
                "INSERT OR IGNORE INTO premium_renewal_reminders (order_id, user_id, months, sent_at) VALUES (?,?,?,?)",
                (order_id, uid, months, now.strftime("%Y-%m-%d %H:%M:%S")),
            )
        except Exception:
            pass
        sent += 1
        time.sleep(0.05)
    return {"ok": True, "sent": sent}


def announce_happy_hour(happy=None):
    hh = happy if isinstance(happy, dict) else get_happy_hour()
    if not hh.get("active"):
        return {"ok": False, "error": "Щасливі години не активні"}
    pct = int(hh.get("pct") or 0)
    ends = str(hh.get("ends_at") or "")
    started = str(hh.get("started_at") or ends or _now())
    text = (
        f"🔥 Щасливі години в Nezuko UC Shop!\n\n"
        f"Зараз −{pct}% на PUBG-паки.\n"
        f"Діє до {ends}.\n"
        "Натисни кнопку нижче й обери пак 🌸"
    )
    channel_result = {"ok": False}
    try:
        channel_result = publish_channel_post(
            "happy_hour",
            started,
            text,
            pack=None,
            button_text="🔥 Відкрити магазин",
        )
    except Exception as exc:
        logging.warning(f"happy hour channel announce failed: {exc}")
        channel_result = {"ok": False, "error": str(exc)}

    def _notify_followers():
        notify = _ctx.get("notify_happy_hour_subscribers")
        if notify:
            try:
                notify(pct, ends)
            except Exception as exc:
                logging.warning(f"happy hour subscriber notify failed: {exc}")
        drops = _ctx.get("notify_price_drops_now")
        if drops:
            try:
                drops()
            except Exception as exc:
                logging.warning(f"happy hour price-drop notify failed: {exc}")

    subscribers = {"ok": True, "queued": True}
    sync = str(os.environ.get("DISABLE_BOT") or "") == "1" or bool(_ctx.get("happy_hour_announce_sync"))
    if sync:
        _notify_followers()
        subscribers = {"ok": True, "queued": False}
    else:
        threading.Thread(target=_notify_followers, daemon=True, name="happy-hour-announce").start()
    return {
        "ok": True,
        "channel": channel_result,
        "subscribers": subscribers,
    }


# ── Admin order decorations ─────────────────────────────────────────────────

def decorate_admin_orders(orders):
    orders = list(orders or [])
    ids = [o.get("chat_id") for o in orders]
    vip_map = load_vip_map(ids)
    for item in orders:
        uid = _parse_int(item.get("chat_id"), 0) or 0
        vip = vip_map.get(uid)
        if vip:
            item["vip"] = vip
            item["vip_badge"] = vip.get("name")
        else:
            item["vip"] = None
            item["vip_badge"] = ""
    orders.sort(key=lambda row: (-int(((row.get("vip") or {}).get("priority") or 0)), str(row.get("created_at") or "")), reverse=False)
    orders.sort(key=lambda row: -int(((row.get("vip") or {}).get("priority") or 0)))
    return orders


def decorate_admin_tickets(tickets):
    tickets = list(tickets or [])
    ids = [t.get("user_id") for t in tickets]
    vip_map = load_vip_map(ids)
    for item in tickets:
        uid = _parse_int(item.get("user_id"), 0) or 0
        vip = vip_map.get(uid) or {}
        item["vip_badge"] = vip.get("name") or ""
        item["vip_priority"] = int(vip.get("priority") or 0)
        cfg = vip_tier_config(vip.get("tier") or 0) or {}
        item["support_priority"] = int(cfg.get("support_priority") or 0)
    tickets.sort(key=lambda row: (-int(row.get("support_priority") or 0), -int(row.get("vip_priority") or 0)))
    return tickets


def catalog_public_payload():
    return {
        "rp_packs": list(RP_PACKS.keys()),
        "bonus_pass_packs": list(BONUS_PASS_PACKS.keys()),
        "vip_packs": list(VIP_PACKS.keys()),
        "vip_tiers": vip_public_catalog(),
        "vip_intro": vip_program_intro(),
        "vip_terms": vip_program_terms(),
        "icons": {
            "rp": "/rp.png",
            "rp_plus": "/rp_plus.png",
            "bonus_pass": "/bonus_pass.png",
            "vip_squad": "/vip_squad.png",
            "vip_conqueror": "/vip_conqueror.png",
            "vip_emperor": "/vip_emperor.png",
        },
    }


def _send_plain(chat_id, text):
    sender = _ctx.get("telegram_sender")
    if sender:
        sender(chat_id, text, None)
        return
    fn = _ctx.get("send_tg_message")
    if fn:
        fn(chat_id, text)


def _send_markup(chat_id, text, markup):
    sender = _ctx.get("telegram_sender")
    if sender:
        try:
            result = sender(chat_id, text, markup)
        except Exception:
            return False
        if isinstance(result, tuple):
            return bool(result[0]) is True
        return bool(result) is True
    fn = _ctx.get("send_tg_message")
    if fn:
        try:
            result = fn(chat_id, text, reply_markup=markup)
            return bool(result) is True
        except TypeError:
            try:
                result = fn(chat_id, text)
                return bool(result) is True
            except Exception:
                return False
        except Exception:
            return False
    return False


def _worker_loop():
    while True:
        try:
            send_prime_renewal_reminders()
        except Exception as exc:
            logging.warning(f"prime reminder worker: {exc}")
        try:
            send_vip_renewal_reminders()
        except Exception as exc:
            logging.warning(f"vip reminder worker: {exc}")
        try:
            send_premium_renewal_reminders()
        except Exception as exc:
            logging.warning(f"premium reminder worker: {exc}")
        try:
            scan_completed_shop_plus()
        except Exception as exc:
            logging.warning(f"shop_plus completion worker: {exc}")
        try:
            scan_emperor_gifts()
        except Exception as exc:
            logging.warning(f"emperor gift worker: {exc}")
        try:
            scan_vip_weekly_spins()
        except Exception as exc:
            logging.warning(f"vip weekly spin worker: {exc}")
        try:
            hh = get_happy_hour()
            if not hh.get("active") and _get_setting("happy_hour", ""):
                stop_happy_hour()
        except Exception as exc:
            logging.warning(f"happy hour worker: {exc}")
        time.sleep(60)


def start_background_jobs():
    global _jobs_started
    with _jobs_lock:
        if _jobs_started:
            return
        _jobs_started = True
    threading.Thread(target=_worker_loop, daemon=True, name="shop-plus-jobs").start()
    logging.info("Shop plus background jobs started")


async def job_queue_tick(context=None):
    try:
        send_prime_renewal_reminders()
        send_vip_renewal_reminders()
        send_premium_renewal_reminders()
        scan_completed_shop_plus()
        scan_emperor_gifts()
        scan_vip_weekly_spins()
    except Exception as exc:
        logging.warning(f"shop_plus job tick: {exc}")
