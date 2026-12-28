"""Owner-only low wallet alerts and nightly shop reports."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import fragment_delivery
import growth_features

ALERT_ENABLED = "wallet_alert_enabled"
ALERT_THRESHOLD = "wallet_alert_threshold"
ALERT_STATE = "wallet_alert_state"
REPORT_ENABLED = "owner_daily_report_enabled"
REPORT_LAST = "owner_daily_report_last_date"

DEFAULT_OWNER_ID = 1440236609
DEFAULT_THRESHOLD = 1.5
MIN_GRAM = 1.0
CHECK_INTERVAL_SEC = 600
REMINDER_SEC = 12 * 3600
REPORT_HOUR = 23

_ctx = {}
_wallet_lock = threading.RLock()
_report_lock = threading.RLock()
_tick_lock = threading.Lock()
_last_wallet_check = None
_report_retry_at = 0.0

_ADDRESS_RE = re.compile(r"^(?:-?\d:[0-9a-fA-F]{64}|[A-Za-z0-9_+/-]{48})$")


def configure(**kwargs):
    _ctx.update(kwargs)


def _exec(sql, params=()):
    return _ctx["db_exec"](sql, params)


def _one(sql, params=()):
    return _ctx["db_query_one"](sql, params)


def _all(sql, params=()):
    return _ctx["db_query"](sql, params) or []


def _read(key, default=""):
    row = _one("SELECT value FROM settings WHERE key=?", (key,))
    if not row or row[0] is None:
        return default
    return str(row[0])


def _write_state(key, value):
    # State is always read directly from the DB, so restarts and stale caches are safe.
    _ctx["set_setting"](key, value)


def _enabled(key):
    return _read(key, "1").strip().lower() not in ("0", "false", "no", "off", "disabled")


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(str(value).strip().replace(",", ".")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def _amount(value):
    n = _number(value)
    if n is not None:
        return max(0.0, n)
    if isinstance(value, str):
        m = re.search(r"-?\d+(?:\.\d+)?", value.replace("\u00a0", "").replace(" ", "").replace(",", "."))
        if m:
            n = _number(m.group(0))
            if n is not None:
                return max(0.0, n)
    return 0.0


def threshold():
    n = _number(_read(ALERT_THRESHOLD, str(DEFAULT_THRESHOLD)))
    if n is None or n < 0 or n > 100000:
        return DEFAULT_THRESHOLD
    return n


def settings():
    return {
        "wallet_alert_enabled": _enabled(ALERT_ENABLED),
        "wallet_alert_threshold": threshold(),
        "daily_report_enabled": _enabled(REPORT_ENABLED),
    }


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    if value in (0, 1) and not isinstance(value, float):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    raise ValueError("Некоректне значення перемикача")


def save_settings(data):
    if not isinstance(data, dict):
        raise ValueError("Некоректні налаштування")
    changes = []
    if "wallet_alert_enabled" in data:
        changes.append((ALERT_ENABLED, "1" if _parse_bool(data["wallet_alert_enabled"]) else "0"))
    if "daily_report_enabled" in data:
        changes.append((REPORT_ENABLED, "1" if _parse_bool(data["daily_report_enabled"]) else "0"))
    if "wallet_alert_threshold" in data:
        n = _number(data["wallet_alert_threshold"])
        if n is None or n < 0 or n > 100000:
            raise ValueError("Поріг має бути числом від 0 до 100000 GRAM")
        changes.append((ALERT_THRESHOLD, f"{n:g}"))
    if not changes:
        raise ValueError("Немає налаштувань для збереження")
    for key, value in changes:
        _ctx["set_setting"](key, value)
    return settings()


def _kyiv(dt=None):
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.astimezone()
    try:
        from zoneinfo import ZoneInfo
        for name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return dt.astimezone(ZoneInfo(name))
            except Exception:
                continue
    except Exception:
        pass
    try:
        import pytz
        for name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return dt.astimezone(pytz.timezone(name))
            except Exception:
                continue
    except Exception:
        pass
    utc = dt.astimezone(timezone.utc)

    def last_sunday(month):
        d = datetime(utc.year, month, 31, 1, tzinfo=timezone.utc)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    offset = 3 if last_sunday(3) <= utc < last_sunday(10) else 2
    return utc.astimezone(timezone(timedelta(hours=offset)))


def _stored_day(value):
    """DB timestamps are written with datetime.now(), i.e. server local time."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _kyiv(value).date()
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return None
    try:
        return _kyiv(datetime.fromisoformat(raw.replace("Z", "+00:00"))).date()
    except (ValueError, OverflowError, OSError):
        return None


def _fmt(n, digits=2):
    text = f"{float(n):.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _public_address():
    address = fragment_delivery.wallet_address()
    # Only a public TON address may appear in a message.
    if address and _ADDRESS_RE.fullmatch(address):
        return address
    return ""


def _safe(text):
    text = str(text)
    secrets = []
    for name in ("FRAGMENT_WALLET_SEED", "FRAGMENT_API_KEY", "TELEGRAM_BOT_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            secrets.append(value)
            if name == "FRAGMENT_WALLET_SEED":
                normalized = " ".join(value.lower().split())
                secrets.append(normalized)
                secrets.append(base64.b64encode(normalized.encode("utf-8")).decode("ascii"))
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "***")
    return text


def _owner():
    raw = (os.environ.get("OWNER_ID") or "").strip()
    if not raw:
        return int(_ctx.get("owner_id") or DEFAULT_OWNER_ID)
    return int(raw)


def _send(text):
    try:
        owner = _owner()
        if owner <= 0:
            return False
        result = growth_features.send_telegram_message(owner, _safe(text))
        if isinstance(result, tuple):
            return bool(result and result[0])
        return bool(result)
    except Exception as exc:
        logging.warning("owner notification send failed: %s", type(exc).__name__)
        return False


def _balances(force=False):
    try:
        data = fragment_delivery.wallet_balances(force=True) if force else fragment_delivery.wallet_balances()
        if not isinstance(data, dict):
            return None
        gram = _number(data.get("ton"))
        usdt = _number(data.get("usdt"))
        if gram is None or usdt is None or gram < 0 or usdt < 0:
            return None
        return {"ton": gram, "usdt": usdt}
    except Exception as exc:
        logging.warning("owner wallet balance check failed: %s", type(exc).__name__)
        return None


def _balance_lines(bal):
    return [f"💎 GRAM: {_fmt(bal['ton'], 4)}", f"💵 USDT: {_fmt(bal['usdt'], 4)}"]


def _load_alert_state():
    raw = _read(ALERT_STATE, "")
    if not raw:
        return {}
    try:
        state = json.loads(raw)
        return state if isinstance(state, dict) else {}
    except (TypeError, ValueError):
        return {}


def check_wallet(now=None, force=False, delivery_failed=False):
    """Check the wallet and notify the owner. Returns a short result code."""
    with _wallet_lock:
        if not _enabled(ALERT_ENABLED):
            return "disabled"
        address = fragment_delivery.wallet_address()
        if not address or not fragment_delivery.is_enabled():
            return "disabled"
        bal = _balances(force=force)
        if bal is None:
            return "unavailable"
        current = _kyiv(now)
        ts = current.timestamp()
        limit = threshold()
        effective = max(MIN_GRAM, limit)
        gram = bal["ton"]
        low = gram < effective
        state = _load_alert_state()
        if state.get("address") and state.get("address") != _public_address():
            state = {}
        was_low = bool(state.get("low"))
        public = _public_address()
        address_line = [f"📍 Адреса гаманця (TON): {public}"] if public else []

        if low:
            last = _number(state.get("last_sent"))
            if was_low and last is not None and ts - last < REMINDER_SEC:
                return "unchanged"
            reminder = was_low and last is not None
            if gram < MIN_GRAM:
                reason = "GRAM менше мінімуму Fragment (1 GRAM). Автовидача може не працювати."
            else:
                reason = f"GRAM менше встановленого порогу ({_fmt(limit, 4)} GRAM)."
            lines = [
                "⚠️ Нагадування: на гаманці Fragment мало GRAM" if reminder else "⚠️ На гаманці Fragment мало GRAM",
                reason,
            ]
            if delivery_failed:
                lines.append("Остання видача не вдалася через нестачу коштів на гаманці.")
            lines += ["", *_balance_lines(bal), *address_line, "",
                      "Поповніть гаманець у мережі TON, щоб автоматична видача працювала без перебоїв."]
            if not _send("\n".join(lines)):
                return "send_failed"
            _write_state(ALERT_STATE, json.dumps({"low": True, "last_sent": ts, "address": public}))
            return "reminded" if reminder else "alerted"

        if was_low:
            lines = ["✅ Гаманець поповнено", "", *_balance_lines(bal), *address_line]
            if not _send("\n".join(lines)):
                return "send_failed"
            _write_state(ALERT_STATE, json.dumps({"low": False, "address": public}))
            return "recovered"
        return "ok"


def on_insufficient_balance():
    """Run an immediate check without delaying or breaking delivery."""
    if not _ctx:
        return

    def _run():
        try:
            check_wallet(force=True, delivery_failed=True)
        except Exception as exc:
            logging.warning("owner wallet alert after delivery failed: %s", type(exc).__name__)

    try:
        threading.Thread(target=_run, daemon=True, name="owner-wallet-alert").start()
    except Exception as exc:
        logging.warning("owner wallet alert could not start: %s", type(exc).__name__)


def _is_test(order_id):
    return str(order_id or "").startswith("TEST-")


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "t")


def _payment_label(method, card_id, bank, payment, crypto, mono_tx):
    method = str(method or "").strip().lower()
    card_id = str(card_id or "").strip().lower()
    bank = str(bank or "").strip().lower()
    payment = str(payment or "").strip().lower()
    crypto = str(crypto or "").strip().upper()
    if method == "crypto_gram" or card_id == "crypto_gram" or crypto in ("GRAM", "TON"):
        return "GRAM (TON)"
    if method in ("crypto_usdt_ton", "crypto_usdt") or card_id in ("crypto_usdt_ton", "crypto_usdt") or crypto == "USDT":
        return "USDT (TON)"
    if method == "referral" or card_id == "referral":
        return "Реферальний баланс"
    if method == "stars" or payment == "stars":
        return "Telegram Stars"
    if mono_tx or card_id == "monobank" or "mono" in bank or "моно" in bank:
        return "Monobank"
    if method == "card" or payment == "card" or card_id or bank:
        return "Картка"
    return "Не вказано"


def build_daily_report(now=None):
    current = _kyiv(now)
    day = current.date()
    lo = (day - timedelta(days=2)).isoformat()
    hi = (day + timedelta(days=3)).isoformat()

    rows = _all(
        "SELECT id, pack, status, created_at, completed_at, amount, payment, payment_bank, "
        "payment_card_id, payment_method, crypto_currency, monobank_tx_id, payment_verified, refunded "
        "FROM orders WHERE (created_at >= ? AND created_at < ?) OR (completed_at >= ? AND completed_at < ?)",
        (lo, hi, lo, hi),
    )
    count = completed = 0
    revenue = profit = 0.0
    profit_ok = True
    payments = {}
    for row in rows:
        (oid, pack, status, created, finished, amount, payment, bank,
         card_id, method, crypto, mono_tx, verified, refunded) = row
        if _is_test(oid) or _truthy(refunded):
            continue
        if str(payment or "").strip().lower() == "bonus":
            continue
        status = str(status or "").strip().lower()
        done = status in ("done", "completed")
        paid = done or status == "paid" or (
            _truthy(verified) and status in ("pending", "waiting", "processing", "failed")
        )
        if not paid:
            continue
        when = (finished or created) if done else created
        if _stored_day(when) != day:
            continue
        value = _amount(amount)
        count += 1
        completed += int(done)
        revenue += value
        label = _payment_label(method, card_id, bank, payment, crypto, mono_tx)
        entry = payments.setdefault(label, [0, 0.0])
        entry[0] += 1
        entry[1] += value
        try:
            margin, _source = growth_features.compute_order_margin_uah(value, pack)
            m = _number(margin)
            if m is None:
                profit_ok = False
            else:
                profit += m
        except Exception as exc:
            profit_ok = False
            logging.warning("owner report margin failed: %s", type(exc).__name__)

    deliveries = {"delivered": 0, "failed": 0, "manual": 0, "uncertain": 0, "processing": 0}
    drows = _all(
        "SELECT order_id, status, created_at, updated_at FROM fragment_deliveries "
        "WHERE COALESCE(NULLIF(updated_at, ''), created_at) >= ? "
        "AND COALESCE(NULLIF(updated_at, ''), created_at) < ?",
        (lo, hi),
    )
    for oid, status, created, updated in drows:
        if _is_test(oid):
            continue
        if _stored_day(updated or created) == day and status in deliveries:
            deliveries[status] += 1

    try:
        users = _all("SELECT first_seen FROM user_profile WHERE first_seen >= ? AND first_seen < ?", (lo, hi))
        new_users = sum(1 for (seen,) in users if _stored_day(seen) == day)
    except Exception as exc:
        logging.warning("owner report users failed: %s", type(exc).__name__)
        new_users = None

    lines = [
        f"📊 Звіт магазину за {day.strftime('%d.%m.%Y')}",
        "",
        f"🛒 Оплачені / виконані замовлення: {count}",
    ]
    if count != completed:
        lines.append(f"   Виконано: {completed} · ще не виконано: {count - completed}")
    lines.append(f"💰 Виручка: {_fmt(revenue)} грн")
    lines.append(
        f"📈 Прибуток (приблизно): {_fmt(profit)} грн" if profit_ok
        else "📈 Прибуток (приблизно): не вдалося розрахувати"
    )
    if payments:
        lines += ["", "💳 Способи оплати:"]
        for label, (n, total) in sorted(payments.items(), key=lambda x: (-x[1][1], x[0])):
            lines.append(f"• {label}: {n} — {_fmt(total)} грн")
    lines += [
        "",
        "🧩 Автовидача Fragment:",
        f"✅ Видано: {deliveries['delivered']}",
        f"❌ Помилки: {deliveries['failed']}",
        f"🖐 Ручна видача: {deliveries['manual']}",
    ]
    if deliveries["uncertain"]:
        lines.append(f"⚠️ Результат невідомий: {deliveries['uncertain']}")
    if deliveries["processing"]:
        lines.append(f"⏳ Виконується: {deliveries['processing']}")
    if new_users is not None:
        lines += ["", f"👥 Нові користувачі: {new_users}"]
    lines += ["", "👛 Баланс гаманця:"]
    bal = _balances() if fragment_delivery.wallet_address() else None
    if bal is None:
        lines.append("не вдалося перевірити")
    else:
        lines += _balance_lines(bal)
    return _safe("\n".join(lines))


def _rowcount(cur):
    try:
        return int(getattr(cur, "rowcount", -1))
    except (TypeError, ValueError):
        return -1


def send_daily_report(now=None):
    """Send today's report once, at or after 23:00 Kyiv time."""
    with _report_lock:
        current = _kyiv(now)
        if current.hour < REPORT_HOUR:
            return "not_due"
        if not _enabled(REPORT_ENABLED):
            return "disabled"
        day = current.date().isoformat()
        previous = _read(REPORT_LAST, "")
        if previous == day:
            return "already_sent"
        text = build_daily_report(current)

        # Claim the day atomically before sending, including across overlapping restarts.
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _exec("INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?,?,?)",
              (REPORT_LAST, "", stamp))
        claimed = _exec(
            "UPDATE settings SET value=?, updated_at=? WHERE key=? AND COALESCE(value, '')=? AND COALESCE(value, '')<>?",
            (day, stamp, REPORT_LAST, previous, day),
        )
        if _rowcount(claimed) != 1:
            return "already_sent"
        if not _send(text):
            _exec("UPDATE settings SET value=?, updated_at=? WHERE key=? AND value=?",
                  (previous, stamp, REPORT_LAST, day))
            return "send_failed"
        return "sent"


def tick(now=None):
    global _last_wallet_check, _report_retry_at
    if not _tick_lock.acquire(blocking=False):
        return
    try:
        mono = time.monotonic()
        if _last_wallet_check is None or mono - _last_wallet_check >= CHECK_INTERVAL_SEC:
            _last_wallet_check = mono
            try:
                check_wallet(now=now)
            except Exception as exc:
                logging.warning("owner wallet check failed: %s", type(exc).__name__)
        if mono >= _report_retry_at:
            try:
                result = send_daily_report(now=now)
                if result == "send_failed":
                    _report_retry_at = mono + 300
            except Exception as exc:
                _report_retry_at = mono + 300
                logging.warning("owner daily report failed: %s", type(exc).__name__)
    finally:
        _tick_lock.release()


async def job_queue_tick(context=None):
    # Network and DB work must not block the Telegram event loop.
    await asyncio.to_thread(tick)


_fallback_started = False


def start_fallback_worker():
    """Used only when the Telegram job queue is unavailable."""
    global _fallback_started
    if _fallback_started:
        return
    _fallback_started = True

    def _run():
        time.sleep(30)
        while True:
            try:
                tick()
            except Exception as exc:
                logging.warning("owner notifications worker failed: %s", type(exc).__name__)
            time.sleep(60)

    threading.Thread(target=_run, daemon=True, name="owner-notifications").start()
