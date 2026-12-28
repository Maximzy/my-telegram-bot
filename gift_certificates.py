"""Gift certificates: buy via the existing order pipeline, redeem to spend-only balance.

Codes are NZK-XXXX-XXXX from a CSPRNG and an unambiguous alphabet.
Redemption is a single-use atomic UPDATE. Gift balance never touches
referral_balances and cannot be withdrawn.
"""
from __future__ import annotations

import logging
import math
import re
import secrets
import threading
from datetime import datetime, timedelta

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"^NZK-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{4}-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{4}$")
AMOUNTS = (100, 200, 500)
PACK_PREFIX = "🎁 Сертифікат "
CATEGORY = "gift_cert"
STATUSES = ("active", "redeemed", "disabled", "expired")
REDEEM_MAX_FAILS = 5
REDEEM_WINDOW_SEC = 15 * 60
EXPIRY_DAYS = 365

_ctx: dict = {}
_lock = threading.RLock()


def configure(**kwargs):
    _ctx.update(kwargs)


def _db_exec(sql, params=()):
    return _ctx["db_exec"](sql, params)


def _db_query(sql, params=()):
    return _ctx["db_query"](sql, params) or []


def _db_query_one(sql, params=()):
    return _ctx["db_query_one"](sql, params)


def _now():
    fn = _ctx.get("created_at_now")
    if fn:
        return fn()
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_now(value=None):
    text = str(value or _now())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19] if fmt.endswith("%S") else text[:10], fmt)
        except ValueError:
            continue
    return datetime.now()


def _rowcount(cur):
    try:
        return int(getattr(cur, "rowcount", -1))
    except (TypeError, ValueError):
        return -1


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default=0.0):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(n):
        return default
    return n


def _in_tx(fn):
    runner = _ctx.get("db_in_transaction")
    if runner:
        return runner(fn)
    return fn(_db_exec, _db_query_one, _db_query)


def pack_name(amount_uah):
    return f"{PACK_PREFIX}{int(amount_uah)} грн"


def is_gift_cert_pack(pack):
    text = str(pack or "")
    return text.startswith(PACK_PREFIX) and any(text == pack_name(a) for a in AMOUNTS)


def amount_from_pack(pack):
    text = str(pack or "")
    if not is_gift_cert_pack(text):
        return None
    for amount in AMOUNTS:
        if text == pack_name(amount):
            return amount
    return None


def normalize_amount(raw):
    try:
        amount = int(raw)
    except (TypeError, ValueError):
        return None
    if amount in AMOUNTS:
        return amount
    return None


def generate_code():
    left = "".join(secrets.choice(ALPHABET) for _ in range(4))
    right = "".join(secrets.choice(ALPHABET) for _ in range(4))
    return f"NZK-{left}-{right}"


def normalize_code(raw):
    text = str(raw or "").strip().upper().replace(" ", "")
    text = text.replace("–", "-").replace("—", "-")
    if text.startswith("NZK") and not text.startswith("NZK-"):
        rest = text[3:].lstrip("-")
        if len(rest) == 8:
            text = f"NZK-{rest[:4]}-{rest[4:]}"
    return text


def stars_for_uah(amount_uah, stars_rate):
    rate = _as_float(stars_rate, 0.0)
    amount = _as_float(amount_uah, 0.0)
    if rate <= 0 or amount <= 0:
        return 0
    return max(1, int(math.ceil(amount / rate)))


def ensure_schema():
    id_type = _ctx.get("id_type") or "INTEGER"
    statements = [
        f"""CREATE TABLE IF NOT EXISTS gift_certificates (
            code TEXT PRIMARY KEY,
            amount_uah REAL NOT NULL,
            buyer_id {id_type},
            order_id TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'active',
            created_at TEXT,
            expires_at TEXT,
            redeemed_by {id_type},
            redeemed_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS gift_balances (
            user_id {id_type} PRIMARY KEY,
            balance_uah REAL DEFAULT 0,
            updated_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS gift_order_holds (
            order_id TEXT PRIMARY KEY,
            user_id {id_type},
            amount_uah REAL,
            status TEXT DEFAULT 'held',
            created_at TEXT,
            refunded_at TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS gift_redeem_attempts (
            user_id {id_type} PRIMARY KEY,
            fail_count INTEGER DEFAULT 0,
            window_start TEXT,
            paused_until TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_certificates_order ON gift_certificates(order_id)",
    ]
    for sql in statements:
        try:
            _db_exec(sql)
        except Exception as exc:
            logging.warning("gift certificates schema skipped: %s (%s)", sql.split("(")[0].strip()[:80], exc)


def get_balance(user_id):
    uid = _as_int(user_id, 0)
    if uid <= 0:
        return 0.0
    row = _db_query_one("SELECT balance_uah FROM gift_balances WHERE user_id=?", (uid,))
    if not row:
        return 0.0
    return round(max(0.0, _as_float(row[0], 0.0)), 2)


def _ensure_balance_row(tx_exec, uid, now):
    tx_exec(
        "INSERT OR IGNORE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
        (uid, 0, now),
    )


def _cert_public(row, include_code=True):
    if not row:
        return None
    status = str(row[4] or "active")
    expires_at = str(row[6] or "")
    if status == "active" and expires_at and expires_at <= _now():
        status = "expired"
    payload = {
        "amount_uah": round(_as_float(row[1], 0.0), 2),
        "buyer_id": _as_int(row[2], 0),
        "order_id": str(row[3] or ""),
        "status": status,
        "created_at": str(row[5] or ""),
        "expires_at": expires_at,
        "redeemed_by": _as_int(row[7], 0) or None,
        "redeemed_at": str(row[8] or "") or None,
    }
    if include_code:
        payload["code"] = str(row[0] or "")
    return payload


def _select_cert_sql():
    return (
        "SELECT code, amount_uah, buyer_id, order_id, status, created_at, expires_at, redeemed_by, redeemed_at "
        "FROM gift_certificates"
    )


def get_by_order(order_id):
    row = _db_query_one(_select_cert_sql() + " WHERE order_id=?", (str(order_id or ""),))
    return _cert_public(row)


def get_by_code(code):
    row = _db_query_one(_select_cert_sql() + " WHERE code=?", (normalize_code(code),))
    return _cert_public(row)


def list_for_buyer(user_id):
    uid = _as_int(user_id, 0)
    rows = _db_query(_select_cert_sql() + " WHERE buyer_id=? ORDER BY created_at DESC", (uid,))
    return [_cert_public(r) for r in rows]


def list_redeemed_by(user_id):
    uid = _as_int(user_id, 0)
    rows = _db_query(_select_cert_sql() + " WHERE redeemed_by=? ORDER BY redeemed_at DESC", (uid,))
    return [_cert_public(r) for r in rows]


def issue_for_paid_order(order_id, buyer_id=None, amount_uah=None, now=None):
    """Create one certificate for a paid gift-cert order. Safe to call twice."""
    order_id = str(order_id or "").strip()
    if not order_id:
        return {"ok": False, "error": "missing order", "created": False}
    existing = get_by_order(order_id)
    if existing:
        return {"ok": True, "created": False, "certificate": existing, "code": existing["code"]}

    order = _db_query_one(
        "SELECT pack, chat_id, amount, status, COALESCE(payment_verified,0) FROM orders WHERE id=?",
        (order_id,),
    )
    if not order:
        return {"ok": False, "error": "order not found", "created": False}
    pack, chat_id, amount_raw, status, verified = order
    if not is_gift_cert_pack(pack):
        return {"ok": False, "error": "not a gift certificate order", "created": False}
    status = str(status or "")
    if status == "canceled":
        return {"ok": False, "error": "order canceled", "created": False}
    paid = int(verified or 0) == 1 or status == "done"
    if not paid:
        return {"ok": False, "error": "payment not confirmed", "created": False}

    uid = _as_int(buyer_id if buyer_id is not None else chat_id, 0)
    catalog_amount = amount_from_pack(pack)
    stored_amount = _as_float(amount_raw, 0.0)
    amount = catalog_amount if catalog_amount else None
    if amount is None:
        return {"ok": False, "error": "invalid certificate amount", "created": False}
    if stored_amount > 0 and abs(stored_amount - float(amount)) > 0.009:
        # Server catalog is authoritative; ignore a mismatched stored amount.
        logging.warning("gift cert amount mismatch order=%s stored=%s catalog=%s", order_id, stored_amount, amount)
    if amount_uah is not None and normalize_amount(amount_uah) not in (None, amount):
        return {"ok": False, "error": "invalid certificate amount", "created": False}

    created_at = now or _now()
    expires_at = (_parse_now(created_at) + timedelta(days=EXPIRY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")

    with _lock:
        existing = get_by_order(order_id)
        if existing:
            return {"ok": True, "created": False, "certificate": existing, "code": existing["code"]}
        last_exc = None
        for _ in range(12):
            code = generate_code()
            try:
                _db_exec(
                    "INSERT INTO gift_certificates (code, amount_uah, buyer_id, order_id, status, created_at, expires_at, redeemed_by, redeemed_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (code, float(amount), uid, order_id, "active", created_at, expires_at, None, None),
                )
                cert = get_by_order(order_id)
                if cert:
                    return {"ok": True, "created": True, "certificate": cert, "code": cert["code"]}
            except Exception as exc:
                last_exc = exc
                existing = get_by_order(order_id)
                if existing:
                    return {"ok": True, "created": False, "certificate": existing, "code": existing["code"]}
                continue
        logging.warning("gift cert issue failed for %s: %s", order_id, last_exc)
        existing = get_by_order(order_id)
        if existing:
            return {"ok": True, "created": False, "certificate": existing, "code": existing["code"]}
        return {"ok": False, "error": "could not issue certificate", "created": False}


def on_payment_confirmed(order_id):
    """Issue a certificate after payment confirmation. No-op for other products."""
    order_id = str(order_id or "").strip()
    if not order_id:
        return None
    try:
        row = _db_query_one("SELECT pack, chat_id, status FROM orders WHERE id=?", (order_id,))
    except Exception as exc:
        logging.warning("gift cert payment hook lookup failed: %s", exc)
        return None
    if not row or not is_gift_cert_pack(row[0]):
        return None
    result = issue_for_paid_order(order_id, buyer_id=row[1])
    if not result.get("ok"):
        return result
    cert = result.get("certificate") or {}
    notify = _ctx.get("notify_buyer")
    if result.get("created") and notify and row[1]:
        try:
            notify(int(row[1]), cert)
        except Exception as exc:
            logging.warning("gift cert buyer notify failed: %s", exc)
    if str(row[2] or "") == "pending":
        try:
            _db_exec(
                "UPDATE orders SET status='done', completed_at=?, payment_verified=1 WHERE id=? AND status=?",
                (_now(), order_id, "pending"),
            )
        except Exception as exc:
            logging.warning("gift cert order complete failed: %s", exc)
    return result


def _attempt_row(uid):
    return _db_query_one(
        "SELECT fail_count, window_start, paused_until FROM gift_redeem_attempts WHERE user_id=?",
        (uid,),
    )


def redeem_pause_remaining(user_id, now=None):
    uid = _as_int(user_id, 0)
    row = _attempt_row(uid)
    if not row:
        return 0
    paused_until = str(row[2] or "")
    current = now or _now()
    if paused_until and paused_until > current:
        try:
            delta = _parse_now(paused_until) - _parse_now(current)
            return max(1, int(delta.total_seconds()))
        except Exception:
            return REDEEM_WINDOW_SEC
    return 0


def _record_failed_redeem(uid, now):
    row = _attempt_row(uid)
    window_start = now
    fail_count = 1
    paused_until = ""
    if row:
        prev_start = str(row[1] or "")
        prev_count = _as_int(row[0], 0)
        if prev_start and (_parse_now(now) - _parse_now(prev_start)).total_seconds() < REDEEM_WINDOW_SEC:
            window_start = prev_start
            fail_count = prev_count + 1
        if fail_count >= REDEEM_MAX_FAILS:
            paused_until = (_parse_now(now) + timedelta(seconds=REDEEM_WINDOW_SEC)).strftime("%Y-%m-%d %H:%M:%S")
    _db_exec(
        "INSERT OR REPLACE INTO gift_redeem_attempts (user_id, fail_count, window_start, paused_until) VALUES (?,?,?,?)",
        (uid, fail_count, window_start, paused_until),
    )
    return fail_count, paused_until


def _clear_redeem_attempts(uid):
    try:
        _db_exec("DELETE FROM gift_redeem_attempts WHERE user_id=?", (uid,))
    except Exception:
        pass


def redeem(user_id, code, lang_error=None):
    """Redeem a code once. Credits gift_balances in the same transaction."""
    uid = _as_int(user_id, 0)
    if uid <= 0:
        return {"ok": False, "error": "unauthorized"}
    now = _now()
    remaining = redeem_pause_remaining(uid, now)
    if remaining > 0:
        minutes = max(1, int(math.ceil(remaining / 60.0)))
        return {
            "ok": False,
            "paused": True,
            "retry_after_sec": remaining,
            "error": f"Забагато невдалих спроб. Зачекайте {minutes} хв і спробуйте знову.",
        }

    normalized = normalize_code(code)
    if not CODE_RE.match(normalized):
        fails, paused = _record_failed_redeem(uid, now)
        if paused:
            return {
                "ok": False,
                "paused": True,
                "error": "Забагато невдалих спроб. Зачекайте 15 хв і спробуйте знову.",
            }
        left = max(0, REDEEM_MAX_FAILS - fails)
        return {"ok": False, "error": f"Невірний код сертифіката. Залишилось спроб: {left}."}

    def _redeem(tx_exec, tx_one, tx_query):
        row = tx_one(
            "UPDATE gift_certificates SET status='redeemed', redeemed_by=?, redeemed_at=? "
            "WHERE code=? AND status='active' AND expires_at>? RETURNING amount_uah, buyer_id, order_id",
            (uid, now, normalized, now),
        )
        if not row:
            current = tx_one(_select_cert_sql() + " WHERE code=?", (normalized,))
            return {"updated": False, "current": current}
        amount = round(_as_float(row[0], 0.0), 2)
        if amount <= 0:
            tx_exec(
                "UPDATE gift_certificates SET status='active', redeemed_by=NULL, redeemed_at=NULL WHERE code=? AND redeemed_by=?",
                (normalized, uid),
            )
            return {"updated": False, "current": None, "error": "invalid amount"}
        _ensure_balance_row(tx_exec, uid, now)
        tx_exec(
            "UPDATE gift_balances SET balance_uah=ROUND(balance_uah+?, 2), updated_at=? WHERE user_id=?",
            (amount, now, uid),
        )
        bal = tx_one("SELECT balance_uah FROM gift_balances WHERE user_id=?", (uid,))
        return {
            "updated": True,
            "amount_uah": amount,
            "balance_uah": round(_as_float(bal[0] if bal else amount, amount), 2),
            "buyer_id": _as_int(row[1], 0),
            "order_id": str(row[2] or ""),
        }

    try:
        result = _in_tx(_redeem)
    except Exception as exc:
        logging.warning("gift cert redeem failed: %s", exc)
        return {"ok": False, "error": "Не вдалося активувати сертифікат. Спробуйте ще раз."}

    if result.get("updated"):
        _clear_redeem_attempts(uid)
        invalidate = _ctx.get("invalidate_user_read_cache")
        if invalidate:
            try:
                invalidate(uid)
            except Exception:
                pass
        return {
            "ok": True,
            "amount_uah": result["amount_uah"],
            "balance_uah": result["balance_uah"],
            "code": normalized,
        }

    current = result.get("current")
    fails, paused = _record_failed_redeem(uid, now)
    if paused:
        return {
            "ok": False,
            "paused": True,
            "error": "Забагато невдалих спроб. Зачекайте 15 хв і спробуйте знову.",
        }
    if not current:
        left = max(0, REDEEM_MAX_FAILS - fails)
        return {"ok": False, "error": f"Сертифікат не знайдено. Залишилось спроб: {left}."}
    status = str(current[4] or "")
    expires_at = str(current[6] or "")
    if status == "disabled":
        return {"ok": False, "error": "Цей сертифікат вимкнено."}
    if status == "redeemed":
        return {"ok": False, "error": "Цей сертифікат уже використано."}
    if status == "expired" or (expires_at and expires_at <= now):
        try:
            _db_exec(
                "UPDATE gift_certificates SET status='expired' WHERE code=? AND status='active'",
                (normalized,),
            )
        except Exception:
            pass
        return {"ok": False, "error": "Термін дії сертифіката закінчився."}
    left = max(0, REDEEM_MAX_FAILS - fails)
    return {"ok": False, "error": f"Не вдалося активувати сертифікат. Залишилось спроб: {left}."}


def quote_checkout(user_id, payable_uah, use_balance=False, requested_uah=None):
    payable = max(0.0, round(_as_float(payable_uah, 0.0), 2))
    balance = get_balance(user_id)
    requested = None if requested_uah in (None, "") else _as_float(requested_uah, None)
    if requested is not None and requested < 0:
        return {"ok": False, "error": "Невірна сума подарункового балансу", "balance_uah": balance, "applied_uah": 0.0, "payable_uah": payable, "fully_covered": False}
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
            "error": "Подарунковий баланс недостатній або вже використано",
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


def hold_for_order(user_id, order_id, amount_uah):
    uid = _as_int(user_id, 0)
    order_id = str(order_id or "").strip()
    amount = round(_as_float(amount_uah, 0.0), 2)
    if uid <= 0 or not order_id:
        return {"ok": False, "error": "Невірні дані подарункової оплати"}
    if amount <= 0:
        return {"ok": True, "applied_uah": 0.0, "already": False}
    now = _now()

    def _hold(tx_exec, tx_one, tx_query):
        existing = tx_one("SELECT amount_uah, status FROM gift_order_holds WHERE order_id=?", (order_id,))
        if existing:
            status = str(existing[1] or "")
            held = round(_as_float(existing[0], 0.0), 2)
            if status == "held":
                return {"ok": True, "applied_uah": held, "already": True}
            return {"ok": False, "error": "Подарункову оплату вже оброблено"}
        _ensure_balance_row(tx_exec, uid, now)
        cur = tx_exec(
            "UPDATE gift_balances SET balance_uah=ROUND(balance_uah-?, 2), updated_at=? WHERE user_id=? AND (ROUND(balance_uah, 2) + 0.009) >= ?",
            (amount, now, uid, amount),
        )
        if _rowcount(cur) <= 0:
            return {"ok": False, "error": "Недостатньо коштів на подарунковому балансі"}
        tx_exec(
            "INSERT INTO gift_order_holds (order_id, user_id, amount_uah, status, created_at, refunded_at) VALUES (?,?,?,?,?,?)",
            (order_id, uid, amount, "held", now, ""),
        )
        return {"ok": True, "applied_uah": amount, "already": False}

    try:
        result = _in_tx(_hold)
    except Exception as exc:
        logging.warning("gift hold failed: %s", exc)
        return {"ok": False, "error": "Не вдалося списати подарунковий баланс"}
    if result.get("ok"):
        result["balance_uah"] = get_balance(uid)
    return result


def refund_for_order(order_id):
    order_id = str(order_id or "").strip()
    if not order_id:
        return {"ok": False, "refunded_uah": 0.0}
    now = _now()

    def _refund(tx_exec, tx_one, tx_query):
        row = tx_one("SELECT user_id, amount_uah, status FROM gift_order_holds WHERE order_id=?", (order_id,))
        if not row:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        uid = _as_int(row[0], 0)
        amount = round(_as_float(row[1], 0.0), 2)
        status = str(row[2] or "")
        if status == "refunded":
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        if status != "held" or amount <= 0 or uid <= 0:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        cur = tx_exec(
            "UPDATE gift_order_holds SET status='refunded', refunded_at=? WHERE order_id=? AND status='held'",
            (now, order_id),
        )
        if _rowcount(cur) <= 0:
            return {"ok": True, "refunded_uah": 0.0, "already": True}
        _ensure_balance_row(tx_exec, uid, now)
        tx_exec(
            "UPDATE gift_balances SET balance_uah=ROUND(balance_uah+?, 2), updated_at=? WHERE user_id=?",
            (amount, now, uid),
        )
        return {"ok": True, "refunded_uah": amount, "already": False, "user_id": uid}

    try:
        return _in_tx(_refund)
    except Exception as exc:
        logging.warning("gift refund failed for %s: %s", order_id, exc)
        return {"ok": False, "refunded_uah": 0.0}


def admin_list(limit=200):
    limit = max(1, min(500, _as_int(limit, 200)))
    rows = _db_query(_select_cert_sql() + " ORDER BY created_at DESC LIMIT ?", (limit,))
    items = []
    now = _now()
    for row in rows:
        item = _cert_public(row)
        if item and item["status"] == "active" and item["expires_at"] and item["expires_at"] <= now:
            item["status"] = "expired"
        items.append(item)
    return items


def admin_disable(code):
    normalized = normalize_code(code)
    if not CODE_RE.match(normalized):
        return {"ok": False, "error": "Невірний код сертифіката"}
    row = _db_query_one(_select_cert_sql() + " WHERE code=?", (normalized,))
    if not row:
        return {"ok": False, "error": "Сертифікат не знайдено"}
    status = str(row[4] or "")
    if status == "redeemed":
        return {"ok": False, "error": "Сертифікат уже використано"}
    if status == "disabled":
        return {"ok": True, "already": True, "certificate": _cert_public(row)}
    cur = _db_exec(
        "UPDATE gift_certificates SET status='disabled' WHERE code=? AND status IN ('active','expired')",
        (normalized,),
    )
    if _rowcount(cur) <= 0:
        fresh = get_by_code(normalized)
        return {"ok": False, "error": "Не вдалося вимкнути сертифікат", "certificate": fresh}
    return {"ok": True, "certificate": get_by_code(normalized)}


def public_catalog(stars_rate):
    items = []
    for amount in AMOUNTS:
        items.append({
            "amount_uah": amount,
            "pack": pack_name(amount),
            "stars": stars_for_uah(amount, stars_rate),
            "category": CATEGORY,
        })
    return items
