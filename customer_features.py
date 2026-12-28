"""Customer-facing extras: New Year mode, step-by-step order progress, FAQ.

Zero-cost features. Nothing here changes payment, Monobank, FazerCards or
Fragment logic; it only reads existing data and a few settings rows.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime

_ctx: dict = {}


def configure(**kwargs):
    _ctx.update(kwargs)


def _db_query(sql, params=()):
    fn = _ctx.get("db_query")
    return fn(sql, params) if fn else []


def _db_query_one(sql, params=()):
    fn = _ctx.get("db_query_one")
    return fn(sql, params) if fn else None


def _get_setting(key, default=""):
    fn = _ctx.get("get_setting")
    try:
        return fn(key, default) if fn else default
    except Exception:
        return default


def _set_setting(key, value):
    fn = _ctx.get("set_setting")
    if fn:
        fn(key, value)


def _kyiv_now(now=None):
    fn = _ctx.get("kyiv_now")
    if fn:
        return fn(now)
    return now or datetime.now()


# ── New Year mode ─────────────────────────────────────────────────────────
NY_MODE_KEY = "newyear_mode"            # auto | on | off
NY_PROMO_KEY = "newyear_promo_code"
NY_START_KEY = "newyear_start"          # MM-DD
NY_END_KEY = "newyear_end"              # MM-DD
NY_DEFAULT_START = "12-20"
NY_DEFAULT_END = "01-14"
_MMDD_RE = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_PROMO_RE = re.compile(r"^[A-Z0-9_\-]{1,32}$")


def _norm_mmdd(raw, default):
    text = str(raw or "").strip()
    if _MMDD_RE.match(text):
        return text
    return default


def newyear_settings():
    mode = str(_get_setting(NY_MODE_KEY, "auto") or "auto").strip().lower()
    if mode not in ("auto", "on", "off"):
        mode = "auto"
    return {
        "mode": mode,
        "promo_code": str(_get_setting(NY_PROMO_KEY, "") or "").strip().upper(),
        "start": _norm_mmdd(_get_setting(NY_START_KEY, NY_DEFAULT_START), NY_DEFAULT_START),
        "end": _norm_mmdd(_get_setting(NY_END_KEY, NY_DEFAULT_END), NY_DEFAULT_END),
    }


def in_newyear_window(kyiv_dt, start=NY_DEFAULT_START, end=NY_DEFAULT_END) -> bool:
    """True when the Kyiv calendar date is inside [start, end] (inclusive).

    The window may wrap over New Year (e.g. 12-20 .. 01-14).
    """
    cur = f"{kyiv_dt.month:02d}-{kyiv_dt.day:02d}"
    start = _norm_mmdd(start, NY_DEFAULT_START)
    end = _norm_mmdd(end, NY_DEFAULT_END)
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end


def newyear_active(now=None, settings=None) -> bool:
    s = settings or newyear_settings()
    if s["mode"] == "on":
        return True
    if s["mode"] == "off":
        return False
    return in_newyear_window(_kyiv_now(now), s["start"], s["end"])


def _promo_public_info(code):
    """Look up an existing promo code. Returns None if missing or exhausted."""
    if not code:
        return None
    try:
        row = _db_query_one(
            "SELECT code, bonus_type, bonus_value, uses_left, COALESCE(secret,0) FROM promo_codes WHERE UPPER(code)=?",
            (code.upper(),),
        )
    except Exception as exc:
        logging.warning("newyear promo lookup failed: %s", exc)
        return None
    if not row:
        return None
    uses_left = row[3]
    if uses_left is not None and int(uses_left) != -1 and int(uses_left) <= 0:
        return None
    if len(row) > 4 and int(row[4] or 0) == 1:
        return None
    return {"code": str(row[0]), "bonus_type": str(row[1] or ""), "bonus_value": row[2]}


_ny_cache = {"at": 0.0, "payload": None, "day": ""}
_ny_lock = threading.Lock()
NY_CACHE_TTL_SEC = 30


def invalidate_newyear_cache():
    with _ny_lock:
        _ny_cache["payload"] = None


def newyear_public_payload(now=None):
    """Cached for a short time so the public endpoint does not hit the DB on every open."""
    if now is None:
        day = _kyiv_now(None).strftime("%Y-%m-%d")
        with _ny_lock:
            cached = _ny_cache["payload"]
            if cached is not None and _ny_cache["day"] == day and (time.time() - _ny_cache["at"]) < NY_CACHE_TTL_SEC:
                return dict(cached)
        payload = _build_newyear_public_payload(None)
        with _ny_lock:
            _ny_cache.update(at=time.time(), payload=dict(payload), day=day)
        return payload
    return _build_newyear_public_payload(now)


def _build_newyear_public_payload(now=None):
    s = newyear_settings()
    active = newyear_active(now, s)
    promo = _promo_public_info(s["promo_code"]) if active else None
    return {
        "active": bool(active),
        "mode": s["mode"],
        "promo_code": promo["code"] if promo else "",
        "promo_bonus_type": promo["bonus_type"] if promo else "",
        "start": s["start"],
        "end": s["end"],
    }


def newyear_admin_payload(now=None):
    s = newyear_settings()
    payload = newyear_public_payload(now)
    payload["configured_promo_code"] = s["promo_code"]
    payload["promo_exists"] = bool(_promo_public_info(s["promo_code"])) if s["promo_code"] else False
    payload["in_window"] = in_newyear_window(_kyiv_now(now), s["start"], s["end"])
    return payload


def _text_field(value):
    """Settings must be plain strings (or empty). Returns None for wrong types."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value)


def _valid_mmdd(text):
    if not _MMDD_RE.match(text):
        return False
    month, day = int(text[:2]), int(text[3:])
    try:
        datetime(2024, month, day)  # 2024 is a leap year, so 02-29 is allowed
    except ValueError:
        return False
    return True


def save_newyear_settings(data):
    if not isinstance(data, dict):
        return {"ok": False, "error": "Невірні дані"}
    if "newyear_mode" in data:
        raw_mode = _text_field(data.get("newyear_mode"))
        if raw_mode is None:
            return {"ok": False, "error": "Режим Нового року: auto, on або off"}
        mode = raw_mode.strip().lower() or "auto"
        if mode not in ("auto", "on", "off"):
            return {"ok": False, "error": "Режим Нового року: auto, on або off"}
        _set_setting(NY_MODE_KEY, mode)
    if "newyear_promo_code" in data:
        raw_code = _text_field(data.get("newyear_promo_code"))
        if raw_code is None or len(raw_code) > 64:
            return {"ok": False, "error": "Промокод: лише латинські літери, цифри, - та _ (до 32 символів)"}
        code = raw_code.strip().upper()
        if code and not _PROMO_RE.match(code):
            return {"ok": False, "error": "Промокод: лише латинські літери, цифри, - та _ (до 32 символів)"}
        if code:
            row = _db_query_one("SELECT code FROM promo_codes WHERE UPPER(code)=?", (code,))
            if not row:
                return {"ok": False, "error": f"Промокод {code} не знайдено. Спочатку створіть його в розділі промокодів."}
            code = str(row[0]).upper()
        _set_setting(NY_PROMO_KEY, code)
    for key, default in ((NY_START_KEY, NY_DEFAULT_START), (NY_END_KEY, NY_DEFAULT_END)):
        if key in data:
            raw_val = _text_field(data.get(key))
            if raw_val is None or len(raw_val) > 10:
                return {"ok": False, "error": "Дати Нового року у форматі ММ-ДД, наприклад 12-20"}
            val = raw_val.strip() or default
            if not _valid_mmdd(val):
                return {"ok": False, "error": "Дати Нового року у форматі ММ-ДД, наприклад 12-20"}
            _set_setting(key, val)
    invalidate_newyear_cache()
    return {"ok": True}


# ── Order progress ────────────────────────────────────────────────────────
_CANCELED = {"canceled", "cancelled", "denied"}
_FAILED = {"failed"}
_REFUNDED = {"refunded"}


def _fmt_ts(value):
    text = str(value or "").strip()
    return text[:16] if text else ""


def derive_order_progress(order, delivery=None, refund=None):
    """Build the step tracker for one order from existing data.

    order: dict with status, created_at, completed_at, payment_verified, auto_delivered
    delivery: fragment_deliveries row dict (status, created_at, updated_at) or None
    refund: refund_requests row dict (status, created_at, resolved_at) or None
    """
    status = str(order.get("status") or "").strip().lower()
    created = _fmt_ts(order.get("created_at"))
    completed = _fmt_ts(order.get("completed_at"))
    verified = int(order.get("payment_verified") or 0) == 1
    d_status = str((delivery or {}).get("status") or "").strip().lower()
    d_created = _fmt_ts((delivery or {}).get("created_at"))
    d_updated = _fmt_ts((delivery or {}).get("updated_at"))
    r_status = str((refund or {}).get("status") or "").strip().lower()

    steps = [
        {"key": "created", "state": "done", "at": created},
        {"key": "paid", "state": "todo", "at": ""},
        {"key": "delivering", "state": "todo", "at": ""},
        {"key": "delivered", "state": "todo", "at": ""},
    ]
    final = ""
    note = ""

    delivering_started = (
        status in ("processing", "done")
        or verified
        or d_status in ("processing", "delivered", "manual", "failed", "uncertain")
    )

    if status == "done":
        steps[1]["state"] = "done"
        steps[2]["state"] = "done"
        steps[2]["at"] = d_created
        steps[3]["state"] = "done"
        steps[3]["at"] = completed or (d_updated if d_status == "delivered" else "")
        current = "delivered"
    elif status in _REFUNDED or r_status == "done":
        steps[1]["state"] = "done" if (verified or delivering_started) else "todo"
        final = "refunded"
        current = "refunded"
        if refund:
            steps.append({"key": "refunded", "state": "final", "at": _fmt_ts(refund.get("resolved_at"))})
        else:
            steps.append({"key": "refunded", "state": "final", "at": ""})
    elif status in _CANCELED:
        final = "canceled"
        current = "canceled"
        steps.append({"key": "canceled", "state": "final", "at": ""})
    elif status in _FAILED:
        steps[1]["state"] = "done"
        steps[2]["state"] = "error"
        final = "failed"
        current = "failed"
    else:
        # pending / processing / waiting
        if delivering_started:
            steps[1]["state"] = "done"
            steps[2]["state"] = "current"
            steps[2]["at"] = d_created
            current = "delivering"
            if d_status in ("manual", "failed", "uncertain"):
                note = "manual"
        else:
            steps[1]["state"] = "current"
            current = "awaiting_payment"
        if r_status == "pending":
            note = "refund_pending"
        elif r_status == "rejected":
            note = "refund_rejected"

    return {"current": current, "final": final, "note": note, "steps": steps}


def _rows_by_order(sql, ids):
    if not ids:
        return {}
    placeholders = ",".join(["?"] * len(ids))
    try:
        rows = _db_query(sql.format(placeholders=placeholders), tuple(ids))
    except Exception as exc:
        logging.warning("order progress lookup failed: %s", exc)
        return {}
    return {str(r[0]): r for r in rows or []}


def attach_order_progress(orders):
    """Attach a 'progress' tracker to each order dict (orders already belong to the caller)."""
    if not orders:
        return orders
    ids = [str(o.get("id")) for o in orders if o.get("id") is not None]
    base = _rows_by_order(
        "SELECT id, status, created_at, completed_at, COALESCE(payment_verified,0), COALESCE(auto_delivered,0) "
        "FROM orders WHERE id IN ({placeholders})",
        ids,
    )
    deliveries = _rows_by_order(
        "SELECT order_id, status, created_at, updated_at FROM fragment_deliveries WHERE order_id IN ({placeholders})",
        ids,
    )
    refunds = _rows_by_order(
        "SELECT order_id, status, created_at, resolved_at FROM refund_requests WHERE order_id IN ({placeholders})",
        ids,
    )
    for o in orders:
        oid = str(o.get("id"))
        row = base.get(oid)
        if row:
            info = {
                "status": row[1],
                "created_at": row[2],
                "completed_at": row[3],
                "payment_verified": row[4],
                "auto_delivered": row[5],
            }
        else:
            info = {"status": o.get("status"), "created_at": o.get("created_at")}
        d = deliveries.get(oid)
        delivery = {"status": d[1], "created_at": d[2], "updated_at": d[3]} if d else None
        r = refunds.get(oid)
        refund = {"status": r[1], "created_at": r[2], "resolved_at": r[3]} if r else None
        try:
            o["progress"] = derive_order_progress(info, delivery, refund)
        except Exception as exc:
            logging.warning("order progress failed for %s: %s", oid, exc)
    return orders


# ── FAQ ───────────────────────────────────────────────────────────────────
def manager_url():
    fn = _ctx.get("manager_dm_url")
    try:
        return fn() if fn else "https://t.me/Manager_Nezuko"
    except Exception:
        return "https://t.me/Manager_Nezuko"


FAQ = {
    "uk": [
        ("Як оплатити замовлення?",
         "• Карткою: PUBG-товари оплачуються переказом на картку. Для Monobank оплата перевіряється автоматично. Для інших карток додайте скріншот квитанції або посилання на чек.\n"
         "• Криптою (GRAM або USDT у мережі TON): доступно для зірок і Premium Telegram. Після створення замовлення ви отримаєте унікальний коментар (Memo) — номер замовлення. Обов'язково вкажіть його при переказі, інакше оплату не можна буде зіставити автоматично. Надсилайте лише в мережі TON.\n"
         "• Telegram Stars: у боті за зірки можна купити бали, які потім можна витратити на знижку."),
        ("Я оплатив криптою без коментаря. Що робити?",
         "Надішліть скріншот чека або хеш транзакції адміну в чат бота чи менеджеру — оплату перевірять вручну."),
        ("Скільки чекати видачу?",
         "Зірки та Premium Telegram часто видаються автоматично невдовзі після підтвердження оплати. Інші товари видає адміністратор вручну, зазвичай протягом кількох хвилин, але іноді довше (наприклад, уночі). Якщо замовлення довго очікує, бот надішле повідомлення, що про нього не забули."),
        ("Замовлення зависло. Що робити?",
         "Відкрийте вкладку «📦 Замовлення» і подивіться етап замовлення. Якщо воно довго не змінюється, напишіть менеджеру або створіть тікет у розділі «Підтримка» і вкажіть номер замовлення."),
        ("Як повернути гроші?",
         "Повернення можна запросити лише для замовлення, яке ще очікує видачі. У повідомленні бота про затримку натисніть «💸 Повернути гроші» і надішліть 16-значний номер картки для повернення. Адміністратор розглядає запит і підтверджує або відхиляє його. Якщо замовлення вже виконано, напишіть менеджеру. Якщо замовлення скасував адміністратор, використані бонуси, бали та знижки повертаються на ваш рахунок."),
        ("Чи можна купити для іншого користувача?",
         "Так. Для зірок і Premium Telegram вкажіть @тег отримувача під час оформлення. Для PUBG увімкніть «🎁 Це подарунок другу» і вкажіть ігровий ID отримувача."),
        ("Як використати промокод?",
         "Відкрийте «Сервіси» → «🎁 Бонуси», введіть промокод і натисніть стрілку. Отриманий бонус або знижку можна вибрати під час оформлення замовлення."),
    ],
    "ru": [
        ("Как оплатить заказ?",
         "• Картой: товары PUBG оплачиваются переводом на карту. Для Monobank оплата проверяется автоматически. Для других карт добавьте скриншот квитанции или ссылку на чек.\n"
         "• Криптой (GRAM или USDT в сети TON): доступно для звёзд и Premium Telegram. После создания заказа вы получите уникальный комментарий (Memo) — номер заказа. Обязательно укажите его при переводе, иначе оплату нельзя будет сопоставить автоматически. Отправляйте только в сети TON.\n"
         "• Telegram Stars: в боте за звёзды можно купить баллы, которые потом можно потратить на скидку."),
        ("Я оплатил криптой без комментария. Что делать?",
         "Отправьте скриншот чека или хеш транзакции админу в чат бота или менеджеру — оплату проверят вручную."),
        ("Сколько ждать выдачу?",
         "Звёзды и Premium Telegram часто выдаются автоматически вскоре после подтверждения оплаты. Остальные товары выдаёт администратор вручную, обычно в течение нескольких минут, но иногда дольше (например, ночью). Если заказ долго ожидает, бот пришлёт сообщение, что о нём не забыли."),
        ("Заказ завис. Что делать?",
         "Откройте вкладку «📦 Заказы» и посмотрите этап заказа. Если он долго не меняется, напишите менеджеру или создайте тикет в разделе «Поддержка» и укажите номер заказа."),
        ("Как вернуть деньги?",
         "Возврат можно запросить только для заказа, который ещё ожидает выдачи. В сообщении бота о задержке нажмите «💸 Вернуть деньги» и отправьте 16-значный номер карты для возврата. Администратор рассматривает запрос и подтверждает или отклоняет его. Если заказ уже выполнен, напишите менеджеру. Если заказ отменил администратор, использованные бонусы, баллы и скидки возвращаются на ваш счёт."),
        ("Можно ли купить для другого пользователя?",
         "Да. Для звёзд и Premium Telegram укажите @тег получателя при оформлении. Для PUBG включите «🎁 Это подарок другу» и укажите игровой ID получателя."),
        ("Как использовать промокод?",
         "Откройте «Сервисы» → «🎁 Бонусы», введите промокод и нажмите стрелку. Полученный бонус или скидку можно выбрать при оформлении заказа."),
    ],
    "en": [
        ("How do I pay for an order?",
         "• By card: PUBG items are paid by card transfer. Monobank payments are checked automatically. For other cards, attach a receipt screenshot or receipt link.\n"
         "• With crypto (GRAM or USDT on the TON network): available for Telegram Stars and Premium. After creating the order you get a unique comment (Memo) — the order number. Always include it in the transfer, otherwise the payment cannot be matched automatically. Send only on the TON network.\n"
         "• Telegram Stars: in the bot, Stars can buy points, which can later be spent on a discount."),
        ("I paid with crypto without the comment. What now?",
         "Send the receipt screenshot or transaction hash to the admin in the bot chat or to the manager — the payment will be checked manually."),
        ("How long does delivery take?",
         "Telegram Stars and Premium are often delivered automatically soon after the payment is confirmed. Other items are delivered manually by the admin, usually within a few minutes, sometimes longer (for example at night). If an order waits long, the bot sends a message that it has not been forgotten."),
        ("My order is stuck. What should I do?",
         "Open the “📦 Orders” tab and check the order stage. If it does not change for a long time, message the manager or create a ticket in “Support” and include the order number."),
        ("How do refunds work?",
         "A refund can be requested only for an order that is still waiting for delivery. In the bot's delay message tap “💸 Request a refund” and send the 16-digit card number for the refund. The admin reviews the request and approves or rejects it. If the order is already completed, contact the manager. If the admin cancels an order, used bonuses, points and discounts are returned to your account."),
        ("Can I buy for another user?",
         "Yes. For Telegram Stars and Premium, enter the recipient's @username at checkout. For PUBG, enable “🎁 This is a gift for a friend” and enter the recipient's game ID."),
        ("How do I use a promo code?",
         "Open “Services” → “🎁 Bonuses”, enter the promo code and tap the arrow. The bonus or discount you get can be selected at checkout."),
    ],
}


def faq_items(lang="uk"):
    code = lang if lang in FAQ else "uk"
    return [{"q": q, "a": a} for q, a in FAQ[code]]


def faq_text(lang="uk"):
    titles = {"uk": "❓ <b>Часті питання</b>", "ru": "❓ <b>Частые вопросы</b>", "en": "❓ <b>FAQ</b>"}
    code = lang if lang in FAQ else "uk"
    parts = [titles[code]]
    for q, a in FAQ[code]:
        parts.append(f"<b>{q}</b>\n{a}")
    return "\n\n".join(parts)
