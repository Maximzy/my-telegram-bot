#!/usr/bin/env python3
"""1% next-order discount for leaving a review, with anti-abuse rules."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609

GRANT_USER = 884001
NO_ORDER_USER = 884002
SPAM_USER = 884003
STACK_USER = 884004
APPLY_USER = 884005
CANCEL_USER = 884006
TG_USER = 884007
BOT_REVIEW_USER = 884008
CHOICE_USER = 884009
PENDING_ORDER_USER = 884010

UC_PACK = "60 UC - 40 грн"
STARS_PACK = "⭐ 100 Зірок Telegram"
HTML_PATH = ROOT / "miniapp.html"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Rev", "username": "revuser"}, separators=(",", ":"))
    fields = {"auth_date": str(int(__import__("time").time())), "query_id": "AAErev", "user": user}
    return build_telegram_init_data(fields, BOT_TOKEN)


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, (json.loads(raw) if raw else {})
        except Exception:
            return exc.code, {"raw": raw}


class ReviewDiscountTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    plus = None
    growth = None
    token = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = "/tmp/nezuko-review-discount-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import shop_plus as plus_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.plus = plus_mod
        cls.growth = growth_mod
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        status, payload = _http_json(f"{cls.base}/api/admin/auth", method="POST", body={"password": ADMIN_PASSWORD})
        if status != 200 or not payload.get("token"):
            raise RuntimeError(f"admin auth failed: {status} {payload}")
        cls.token = payload["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.plus.stop_happy_hour()
        self.plus.save_settings({"channel_gate_enabled": False})
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()

    # ── helpers ──
    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(f"{self.base}{path}", method=method, body=body,
                          headers={"X-Telegram-Init-Data": _signed_init_data(user_id)})

    def _admin(self, path, method="GET", body=None):
        return _http_json(f"{self.base}{path}", method=method, body=body, headers={"X-Admin-Token": self.token})

    def _reset(self, user_id):
        m = self.main
        for sql in (
            "DELETE FROM orders WHERE chat_id=?",
            "DELETE FROM review_discounts WHERE user_id=?",
            "DELETE FROM review_discount_grants WHERE user_id=?",
            "DELETE FROM user_bonuses WHERE user_id=?",
            "DELETE FROM ref_discounts WHERE user_id=?",
        ):
            m.db_exec(sql, (user_id,))
        try:
            m.db_exec("DELETE FROM review_pending WHERE user_id=?", (user_id,))
        except Exception:
            pass
        m.invalidate_all_read_caches()

    def _oid(self, name):
        ids = self.__dict__.setdefault("_oids", {})
        if name not in ids:
            ids[name] = f"{name}-{uuid.uuid4().hex[:8].upper()}"
        return ids[name]

    def _done_order(self, user_id, order_id, status="done"):
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            (order_id, "revuser", UC_PACK, status, user_id, "51238840", self.main.created_at_now(), "40"),
        )

    def _review(self, user_id, text="Все супер, дякую!"):
        return self._user("/api/submit-review", user_id, method="POST",
                          body={"user_id": user_id, "username": "revuser", "text": text})

    def _available(self, user_id):
        return self.main.review_discount_available(user_id)

    def _order_body(self, user_id, pack, **extra):
        body = {"user_id": user_id, "username": "revuser", "pack": pack,
                "player_id": "51238840", "player_nick": "RevBuyer", "amount": 0}
        body.update(extra)
        return body

    # ── tests ──
    def test_migration_tables_exist(self):
        self.main.db_query("SELECT user_id, available, pct FROM review_discounts LIMIT 1")
        self.main.db_query("SELECT user_id, grant_key FROM review_discount_grants LIMIT 1")
        self.main.db_query("SELECT review_discount_used FROM orders LIMIT 1")

    def test_review_grants_one_percent_after_completed_order(self):
        self._reset(GRANT_USER)
        self._done_order(GRANT_USER, self._oid("RDGRANT1"))
        status, payload = self._review(GRANT_USER)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("review_discount_granted"), payload)
        self.assertTrue(payload.get("review_discount_available"), payload)
        self.assertTrue(self._available(GRANT_USER))
        status, profile = self._user(f"/api/profile?user_id={GRANT_USER}", GRANT_USER)
        self.assertEqual(status, 200, profile)
        self.assertTrue(profile.get("review_discount_available"), profile)
        self.assertEqual(int(profile.get("review_discount_pct") or 0), 1)

    def test_review_without_completed_order_grants_nothing(self):
        self._reset(NO_ORDER_USER)
        self._done_order(NO_ORDER_USER, self._oid("RDPEND1"), status="pending")
        status, payload = self._review(NO_ORDER_USER)
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload.get("review_discount_granted"), payload)
        self.assertFalse(self._available(NO_ORDER_USER))

    def test_multiple_reviews_never_stack_above_one_percent(self):
        self._reset(STACK_USER)
        for i in range(4):
            self._done_order(STACK_USER, self._oid(f"RDSTACK{i}"))
        grants = []
        for i in range(3):
            status, payload = self._review(STACK_USER, f"Чудовий магазин {i}")
            self.assertEqual(status, 200, payload)
            grants.append(bool(payload.get("review_discount_granted")))
        self.assertEqual(grants, [True, False, False])
        rows = self.main.db_query("SELECT available, pct FROM review_discounts WHERE user_id=?", (STACK_USER,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0][0]), 1)
        self.assertEqual(int(rows[0][1]), 1)
        status, opts = self._user(f"/api/checkout-discounts?user_id={STACK_USER}&pack={urllib.parse.quote(UC_PACK)}", STACK_USER)
        self.assertEqual(status, 200, opts)
        review_opts = [o for o in opts["options"] if o["kind"] == "review"]
        self.assertEqual(len(review_opts), 1)
        self.assertEqual(int(review_opts[0]["pct"]), 1)

    def test_spam_reviews_cannot_farm_infinite_discounts(self):
        self._reset(SPAM_USER)
        self._done_order(SPAM_USER, self._oid("RDSPAM1"))
        status, first = self._review(SPAM_USER)
        self.assertTrue(first.get("review_discount_granted"), first)
        # Use it on the next order.
        quote = self.plus.quote_pubg_order(SPAM_USER, [UC_PACK], 1)
        status, order = self._user("/api/submit-order", SPAM_USER, method="POST",
                                   body=self._order_body(SPAM_USER, UC_PACK, discount_choice="review"))
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order["final_price"]), int(quote["final_price"]))
        self.assertFalse(self._available(SPAM_USER))
        # More reviews without a NEW completed order: no new discount.
        for i in range(2):
            status, again = self._review(SPAM_USER, f"Ще один відгук {i}")
            self.assertEqual(status, 200, again)
            self.assertFalse(again.get("review_discount_granted"), again)
        self.assertFalse(self._available(SPAM_USER))
        # A new completed order unlocks exactly one more reward.
        self.main._rl_buckets.clear()  # the hourly review limit is separate from the reward rules
        self._done_order(SPAM_USER, self._oid("RDSPAM2"))
        status, fresh = self._review(SPAM_USER, "Нове замовлення, все ок")
        self.assertTrue(fresh.get("review_discount_granted"), fresh)
        status, again = self._review(SPAM_USER, "І ще раз")
        self.assertFalse(again.get("review_discount_granted"), again)

    def test_order_linked_bot_review_rewards_only_its_own_order(self):
        self._reset(BOT_REVIEW_USER)
        self._done_order(BOT_REVIEW_USER, self._oid("RDBOT1"))
        started = self.growth.start_order_review(BOT_REVIEW_USER, self._oid("RDBOT1"), 5)
        self.assertTrue(started.get("ok"), started)
        saved = self.growth.save_order_review(BOT_REVIEW_USER, "Дуже швидко, дякую", username="revuser")
        self.assertTrue(saved.get("ok"), saved)
        self.assertTrue(self.main.grant_review_discount_for_review(BOT_REVIEW_USER, saved.get("order_id")))
        self.assertTrue(self._available(BOT_REVIEW_USER))
        # Same order cannot reward twice.
        self.assertFalse(self.main.grant_review_discount_for_review(BOT_REVIEW_USER, self._oid("RDBOT1")))
        self.main.consume_review_discount(BOT_REVIEW_USER)
        self.assertFalse(self.main.grant_review_discount_for_review(BOT_REVIEW_USER, self._oid("RDBOT1")))
        self.assertFalse(self._available(BOT_REVIEW_USER))
        # Someone else's order cannot be used.
        self._done_order(GRANT_USER + 500, self._oid("RDBOTFOREIGN"))
        self.assertFalse(self.main.grant_review_discount_for_review(BOT_REVIEW_USER, self._oid("RDBOTFOREIGN")))

    def test_review_discount_applied_once_on_next_pubg_order(self):
        self._reset(APPLY_USER)
        self._done_order(APPLY_USER, self._oid("RDAPPLY1"))
        self.assertTrue(self._review(APPLY_USER)[1].get("review_discount_granted"))
        full = int(self.plus.quote_pubg_order(APPLY_USER, [UC_PACK], 0)["final_price"])
        expected = int(self.plus.quote_pubg_order(APPLY_USER, [UC_PACK], 1)["final_price"])
        self.assertLess(expected, full)
        status, opts = self._user(f"/api/checkout-discounts?user_id={APPLY_USER}&pack={urllib.parse.quote(UC_PACK)}", APPLY_USER)
        self.assertEqual(opts.get("default_id"), "review", opts)
        status, order = self._user("/api/submit-order", APPLY_USER, method="POST",
                                   body=self._order_body(APPLY_USER, UC_PACK))
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order["final_price"]), expected)
        self.assertFalse(self._available(APPLY_USER))
        row = self.main.db_query_one("SELECT review_discount_used, ref_discount_used FROM orders WHERE id=?", (order["order_id"],))
        self.assertEqual(int(row[0] or 0), 1)
        self.assertEqual(int(row[1] or 0), 0)
        # Next order is full price: cannot reuse.
        status, second = self._user("/api/submit-order", APPLY_USER, method="POST",
                                    body=self._order_body(APPLY_USER, UC_PACK))
        self.assertEqual(status, 200, second)
        self.assertEqual(int(second["final_price"]), full)
        status, reuse = self._user("/api/submit-order", APPLY_USER, method="POST",
                                   body=self._order_body(APPLY_USER, UC_PACK, discount_choice="review"))
        self.assertEqual(status, 400, reuse)

    def test_explicit_none_keeps_review_discount_for_later(self):
        self._reset(CHOICE_USER)
        self._done_order(CHOICE_USER, self._oid("RDCHOICE1"))
        self.assertTrue(self._review(CHOICE_USER)[1].get("review_discount_granted"))
        full = int(self.plus.quote_pubg_order(CHOICE_USER, [UC_PACK], 0)["final_price"])
        status, order = self._user("/api/submit-order", CHOICE_USER, method="POST",
                                   body=self._order_body(CHOICE_USER, UC_PACK, discount_choice="none"))
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order["final_price"]), full)
        self.assertTrue(self._available(CHOICE_USER))

    def test_bigger_coupon_wins_and_review_discount_is_kept(self):
        self._reset(PENDING_ORDER_USER)
        self._done_order(PENDING_ORDER_USER, self._oid("RDKEEP1"))
        self.assertTrue(self._review(PENDING_ORDER_USER)[1].get("review_discount_granted"))
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (PENDING_ORDER_USER, "discount_small_5", 5, 0, 0, 0, self.main.created_at_now()),
        )
        pct, src, _ = self.main.get_user_discount(PENDING_ORDER_USER, UC_PACK)
        self.assertEqual((pct, src), (5, "promo"))
        status, order = self._user("/api/submit-order", PENDING_ORDER_USER, method="POST",
                                   body=self._order_body(PENDING_ORDER_USER, UC_PACK))
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order["promo_discount"]), 5)
        self.assertTrue(self._available(PENDING_ORDER_USER))

    def test_cancel_restores_review_discount_once(self):
        self._reset(CANCEL_USER)
        self._done_order(CANCEL_USER, self._oid("RDCANCEL1"))
        self.assertTrue(self._review(CANCEL_USER)[1].get("review_discount_granted"))
        status, order = self._user("/api/submit-order", CANCEL_USER, method="POST",
                                   body=self._order_body(CANCEL_USER, UC_PACK, discount_choice="review"))
        self.assertEqual(status, 200, order)
        self.assertFalse(self._available(CANCEL_USER))
        status, canceled = self._admin("/api/admin/action", method="POST",
                                       body={"order_id": order["order_id"], "action": "no"})
        self.assertEqual(status, 200, canceled)
        self.assertTrue(self._available(CANCEL_USER))
        self.main.cancel_order_and_refund(order["order_id"])
        rows = self.main.db_query("SELECT available FROM review_discounts WHERE user_id=?", (CANCEL_USER,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0][0]), 1)

    def test_tg_stars_and_premium_orders_get_one_percent(self):
        self._reset(TG_USER)
        self._done_order(TG_USER, self._oid("RDTG1"))
        self.assertTrue(self._review(TG_USER)[1].get("review_discount_granted"))
        stars = self.main.resolve_tg_order_price(STARS_PACK)
        self.assertTrue(stars.get("ok"), stars)
        base = int(stars["amount"])
        status, order = self._user("/api/submit-tg-order", TG_USER, method="POST",
                                   body={"user_id": TG_USER, "username": "revuser", "pack": STARS_PACK, "tg_tag": "@revuser"})
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order["amount"]), self.plus.apply_percent_discount(base, 1))
        self.assertTrue(order.get("review_discount_used"), order)
        self.assertFalse(self._available(TG_USER))
        status, second = self._user("/api/submit-tg-order", TG_USER, method="POST",
                                    body={"user_id": TG_USER, "username": "revuser", "pack": STARS_PACK, "tg_tag": "@revuser"})
        self.assertEqual(status, 200, second)
        self.assertEqual(int(second["amount"]), base)

        prem = self.main.get_effective_premium_packs()[0]
        self._done_order(TG_USER, self._oid("RDTG2"))
        self.assertTrue(self._review(TG_USER, "Преміум теж супер")[1].get("review_discount_granted"))
        status, p_order = self._user("/api/submit-tg-order", TG_USER, method="POST",
                                     body={"user_id": TG_USER, "username": "revuser", "pack": prem["label"], "tg_tag": "@revuser"})
        self.assertEqual(status, 200, p_order)
        self.assertEqual(int(p_order["amount"]), self.plus.apply_percent_discount(int(prem["price"]), 1))
        self.assertFalse(self._available(TG_USER))

    def test_frontend_badge_hint_and_localization(self):
        html = HTML_PATH.read_text(encoding="utf-8")
        self.assertIn('id="reviewDiscountHint"', html)
        self.assertIn('id="payReviewDiscountBadge"', html)
        self.assertIn('id="tgReviewDiscountBadge"', html)
        self.assertIn("review_discount_available", html)
        self.assertIn("opt.kind === 'review'", html)
        self.assertIn('"review_discount_badge": "🎁 Знижка за відгук -1%"', html)
        self.assertIn('"review_discount_badge": "🎁 Скидка за отзыв -1%"', html)
        self.assertIn('"review_discount_badge": "🎁 Review discount -1%"', html)
        for key in ("review_discount_hint", "review_discount_granted"):
            self.assertEqual(len(re.findall(rf'"{key}":', html)), 3, key)
        self.assertIn("var _reviewDiscountAvailable", html)
        import i18n
        for lang in ("uk", "ru", "en"):
            self.assertIn("review_discount_granted", i18n.BOT[lang])
            self.assertIn("-1%", i18n.BOT[lang]["review_discount_granted"])


if __name__ == "__main__":
    unittest.main()
