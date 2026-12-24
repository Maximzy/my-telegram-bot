#!/usr/bin/env python3
"""Growth features: auto-pricing, cart reminder, points cap, check-in, referrals."""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
BUYER = 880101
REFERRER = 880102
CART_USER = 880103
CHECKIN_USER = 880104
POINTS_USER = 880105
DELAY_USER = 880106
REFUND_USER = 880107
OTHER_USER = 880108
MSG_USER = 880109
REVIEW_USER = 880111
BLOCKED_MSG_USER = 880110
SAVED_USER = 880112
GIFT_USER = 880113
ALERT_USER = 880114
FEED_USER = 880115
OWNER_ID = 1440236609


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Test", "username": "tester"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEgrowth",
        "user": user,
    }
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
            payload = json.loads(raw) if raw else {}
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


class GrowthFeatureTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    token = None
    sent = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-growth-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            if chat_id == BLOCKED_MSG_USER:
                return False, "blocked", "bot was blocked"
            return True, "sent", ""

        def fake_currency():
            return [{"currencyCodeA": 840, "currencyCodeB": 980, "rateSell": 42.0, "rateBuy": 41.5}]

        growth_mod.configure(telegram_sender=fake_sender, currency_fetcher=fake_currency)
        growth_mod._rate_mem.update({"rate": None, "fetched_at": 0.0, "source": ""})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        status, payload = _http_json(
            f"{cls.base}/api/admin/auth",
            method="POST",
            body={"password": ADMIN_PASSWORD},
        )
        if status != 200 or not payload.get("token"):
            raise RuntimeError(f"admin auth failed: {status} {payload}")
        cls.token = payload["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.main.invalidate_settings_cache()
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()
        self.growth.invalidate_public_settings_cache()

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def test_auto_pricing_admin_auth_and_calculation(self):
        status, payload = _http_json(f"{self.base}/api/admin/auto-pricing")
        self.assertIn(status, (401, 403))
        self.assertFalse(payload.get("ok"))
        pack = "60 UC - 40 грн"
        status, payload = self._admin(
            "/api/admin/auto-pricing",
            method="POST",
            body={
                "enabled": True,
                "use_manual_rate": True,
                "manual_rate": 42,
                "round_step": 5,
                "packs": [{"pack": pack, "usd_cost": 1.0, "markup_pct": 20, "markup_uah": 0, "region": "UA"}],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        calc = self.growth.calculate_pack_price(pack, rate=42)
        self.assertIsNotNone(calc)
        self.assertEqual(calc["price"], 55)
        self.assertGreater(calc["profit_uah"], 0)
        self.assertEqual(self.main.get_pack_price(pack), 55)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][pack], 55)
        self._admin("/api/admin/auto-pricing", method="POST", body={"enabled": False})

    def test_points_discount_cap(self):
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_USER, 0))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (1000, POINTS_USER))
        self.growth.save_growth_settings({"points_discount_cap_pct": 15, "points_per_uah": 10})
        quote = self.growth.points_discount_quote(POINTS_USER, 100, 1000)
        self.assertEqual(quote["max_discount_uah"], 15)
        self.assertEqual(quote["discount_uah"], 15)
        self.assertEqual(quote["points_used"], 150)
        self.assertEqual(quote["final_price"], 85)
        status, payload = self._user(
            "/api/points-quote",
            POINTS_USER,
            method="POST",
            body={"user_id": POINTS_USER, "amount": 100, "points_to_spend": 1000},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("discount_uah"), 15)

    def test_cart_progress_and_abandoned_reminder(self):
        pack = "60 UC - 40 грн"
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (CART_USER,))
        self.main.db_exec("DELETE FROM cart_reminders WHERE user_id=?", (CART_USER,))
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (CART_USER,))
        old = (datetime.now() - timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (CART_USER, pack, old),
        )
        progress = self.growth.cart_progress_for_user(CART_USER)
        self.assertGreaterEqual(progress["cart_total"], 1)
        self.assertIn("балів", progress["text"])
        self.sent.clear()
        result = self.growth.remind_abandoned_carts()
        self.assertTrue(result.get("ok"), result)
        self.assertGreaterEqual(result.get("reminded"), 1)
        self.assertTrue(any(item["chat_id"] == CART_USER for item in self.sent))
        self.sent.clear()
        again = self.growth.remind_abandoned_carts()
        self.assertEqual(again.get("reminded"), 0)

    def test_checkin_streak_awards_min_order_bonus(self):
        self.growth.save_growth_settings({"checkin_goal_days": 2, "checkin_bonus_pct": 3, "checkin_min_order": 100})
        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (CHECKIN_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CHECKIN_USER,))
        first = self.growth.perform_checkin(CHECKIN_USER)
        self.assertEqual(first.get("streak"), 1)
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.main.db_exec(
            "UPDATE checkin_streaks SET last_checkin_date=?, streak=1 WHERE user_id=?",
            (yesterday, CHECKIN_USER),
        )
        second = self.growth.perform_checkin(CHECKIN_USER)
        self.assertEqual(second.get("streak"), 2)
        self.assertTrue(second.get("awarded"), second)
        row = self.main.db_query_one(
            "SELECT id, min_amount FROM user_bonuses WHERE user_id=? AND bonus_type=? AND used=0",
            (CHECKIN_USER, "discount_custom_3"),
        )
        self.assertTrue(row)
        self.assertEqual(int(row[1] or 0), 100)
        status, payload = self._user("/api/checkin", CHECKIN_USER, method="POST", body={"user_id": CHECKIN_USER})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("already"))

    def test_checkin_and_profile_accept_64bit_telegram_ids(self):
        big_id = 8744758676
        self.assertGreater(big_id, 2**31 - 1)
        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (big_id,))
        self.main.db_exec("DELETE FROM user_profile WHERE user_id=?", (big_id,))
        self.main.update_user_profile(big_id, username="bigid")
        result = self.growth.perform_checkin(big_id)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("streak"), 1)
        row = self.main.db_query_one("SELECT user_id, streak FROM checkin_streaks WHERE user_id=?", (big_id,))
        self.assertTrue(row)
        self.assertEqual(int(row[0]), big_id)
        self.assertEqual(int(row[1]), 1)
        status, payload = self._user("/api/checkin", big_id, method="POST", body={"user_id": big_id})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("already"), payload)
        status, profile = self._user(f"/api/profile?user_id={big_id}", big_id)
        self.assertEqual(status, 200, profile)
        status, ordered = self._user(
            "/api/submit-order",
            big_id,
            method="POST",
            body={
                "user_id": big_id,
                "username": "bigid",
                "pack": "60 UC - 40 грн",
                "player_id": "5123456789",
                "player_nick": "BigId",
                "amount": 40,
            },
        )
        self.assertEqual(status, 200, ordered)
        self.assertTrue(ordered.get("ok"), ordered)
        saved = self.main.db_query_one("SELECT chat_id FROM orders WHERE id=?", (ordered["order_id"],))
        self.assertEqual(int(saved[0]), big_id)

    def _reset_referral_pair(self, buyer=BUYER, referrer=REFERRER):
        self.growth.init_growth_tables()
        self.growth.save_growth_settings({
            "referral_margin_pct": 10,
            "referral_max_orders": 5,
            "referral_max_uah": 50,
            "referral_min_withdraw_uah": 50,
            "referral_fallback_margin_pct": 20,
        })
        self.main.db_exec("DELETE FROM referrals WHERE referred_id=? OR referrer_id=?", (buyer, referrer))
        self.main.db_exec("DELETE FROM referral_rewards WHERE referred_id=?", (buyer,))
        self.main.db_exec("DELETE FROM ref_discounts WHERE user_id=?", (referrer,))
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (buyer,))
        self.main.db_exec("DELETE FROM referral_earnings WHERE referred_id=? OR referrer_id=?", (buyer, referrer))
        self.main.db_exec("DELETE FROM referral_balances WHERE user_id=?", (referrer,))
        self.main.db_exec("DELETE FROM referral_withdrawals WHERE user_id=?", (referrer,))
        self.main.db_exec("DELETE FROM referral_withdraw_awaiting WHERE user_id=?", (referrer,))
        self.main.db_exec(
            "INSERT OR IGNORE INTO referrals (referrer_id, referred_id, created_at) VALUES (?,?,?)",
            (referrer, buyer, "2026-12-24 10:00"),
        )

    def _insert_done_order(self, order_id, buyer, pack, amount, created_at="2026-12-24 12:00"):
        self.main.db_exec("DELETE FROM orders WHERE id=?", (order_id,))
        self.main.db_exec("DELETE FROM order_growth_rewards WHERE order_id=?", (order_id,))
        self.main.db_exec("DELETE FROM referral_earnings WHERE order_id=?", (order_id,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            (order_id, "buyer", pack, "done", buyer, "51239999", created_at, str(amount)),
        )

    def test_referral_reward_only_after_paid_order(self):
        self._reset_referral_pair()
        awarded = self.growth.award_referral_for_paid_order(BUYER)
        self.assertFalse(awarded)
        discounts = self.main.db_query("SELECT id FROM ref_discounts WHERE user_id=?", (REFERRER,))
        self.assertFalse(discounts)
        self._insert_done_order("REFPAID1", BUYER, "Unknown Pack", 100)
        awarded = self.growth.award_referral_for_paid_order(BUYER, order_id="REFPAID1")
        self.assertTrue(awarded)
        discounts = self.main.db_query("SELECT id FROM ref_discounts WHERE user_id=?", (REFERRER,))
        self.assertFalse(discounts)
        balance = self.growth.get_referral_balance(REFERRER)
        self.assertEqual(balance["balance_uah"], 2.0)
        again = self.growth.award_referral_for_paid_order(BUYER, order_id="REFPAID1")
        self.assertFalse(again)
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["balance_uah"], 2.0)

    def test_referral_margin_from_pack_cost_and_fallback(self):
        self._reset_referral_pair()
        self.main.set_setting("usd_uah_use_manual", "1")
        self.main.set_setting("usd_uah_manual", "42")
        pack = "60 UC - 40 грн"
        self.main.db_exec(
            "INSERT OR REPLACE INTO pack_usd_costs (pack_name, usd_cost, markup_pct, markup_uah, region) VALUES (?,?,?,?,?)",
            (pack, 1.0, 20, 0, "UA"),
        )
        margin, source = self.growth.compute_order_margin_uah(55, pack)
        self.assertEqual(source, "cost")
        self.assertEqual(margin, 13.0)
        fallback_margin, fallback_source = self.growth.compute_order_margin_uah(100, "Mystery Item")
        self.assertEqual(fallback_source, "fallback")
        self.assertEqual(fallback_margin, 20.0)
        zero_margin, zero_source = self.growth.compute_order_margin_uah(0, pack)
        self.assertEqual(zero_source, "zero")
        self.assertEqual(zero_margin, 0.0)
        self._insert_done_order("REFCOST1", BUYER, pack, 55)
        awarded = self.growth.award_referral_for_paid_order(
            BUYER, order_id="REFCOST1", order_amount=55, item_name=pack
        )
        self.assertTrue(awarded)
        row = self.main.db_query_one(
            "SELECT margin_uah, reward_uah, owner_net_uah FROM referral_earnings WHERE order_id=?",
            ("REFCOST1",),
        )
        self.assertEqual(float(row[0]), 13.0)
        self.assertEqual(float(row[1]), 1.3)
        self.assertEqual(float(row[2]), 11.7)
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["balance_uah"], 1.3)

    def test_referral_max_orders_and_uah_caps(self):
        self._reset_referral_pair()
        self.growth.save_growth_settings({
            "referral_margin_pct": 100,
            "referral_fallback_margin_pct": 20,
            "referral_max_orders": 5,
            "referral_max_uah": 50,
        })
        for idx in range(1, 7):
            oid = f"REFCAP{idx}"
            self._insert_done_order(oid, BUYER, "Mystery Item", 100, created_at=f"2026-12-24 12:0{idx}")
            awarded = self.growth.award_referral_for_paid_order(BUYER, order_id=oid, order_amount=100, item_name="Mystery Item")
            if idx <= 2:
                self.assertTrue(awarded, idx)
            elif idx == 3:
                self.assertTrue(awarded)
            else:
                self.assertFalse(awarded, idx)
        rows = self.main.db_query(
            "SELECT reward_uah FROM referral_earnings WHERE referred_id=? ORDER BY created_at, order_id",
            (BUYER,),
        )
        rewards = [round(float(r[0] or 0), 2) for r in rows]
        self.assertEqual(len(rewards), 6)
        self.assertEqual(rewards[:3], [20.0, 20.0, 10.0])
        self.assertEqual(rewards[3:], [0.0, 0.0, 0.0])
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["total_earned_uah"], 50.0)

        other_buyer = 880112
        self._reset_referral_pair(buyer=other_buyer, referrer=REFERRER)
        self.growth.save_growth_settings({"referral_margin_pct": 100, "referral_max_orders": 5, "referral_max_uah": 50})
        for idx in range(1, 7):
            oid = f"REFORD{idx}"
            self._insert_done_order(oid, other_buyer, "Tiny Item", 10, created_at=f"2026-12-24 13:0{idx}")
            awarded = self.growth.award_referral_for_paid_order(
                other_buyer, order_id=oid, order_amount=10, item_name="Tiny Item"
            )
            self.assertEqual(bool(awarded), idx <= 5, idx)
        sixth = self.main.db_query_one("SELECT reward_uah FROM referral_earnings WHERE order_id=?", ("REFORD6",))
        self.assertEqual(float(sixth[0] or 0), 0.0)

    def test_validate_card_number_luhn_and_format_rules(self):
        ok, digits, error = self.growth.validate_card_number("4111111111111111")
        self.assertTrue(ok, error)
        self.assertEqual(digits, "4111111111111111")
        self.assertEqual(error, "")
        ok, digits, error = self.growth.validate_card_number("4111 1111 1111 1111")
        self.assertTrue(ok, error)
        self.assertEqual(digits, "4111111111111111")
        ok, digits, error = self.growth.validate_card_number("5555-5555-5555-4444")
        self.assertTrue(ok, error)
        self.assertEqual(digits, "5555555555554444")
        ok, _digits, error = self.growth.validate_card_number("1234 5678")
        self.assertFalse(ok)
        self.assertEqual(error, "Номер картки має містити 16 цифр")
        ok, _digits, error = self.growth.validate_card_number("4111.1111.1111.1111")
        self.assertFalse(ok)
        self.assertEqual(error, "Номер картки має містити 16 цифр")
        ok, _digits, error = self.growth.validate_card_number("0000 0000 0000 0000")
        self.assertFalse(ok)
        self.assertEqual(error, "Невірний номер картки — перевірте цифри")
        ok, _digits, error = self.growth.validate_card_number("1111111111111111")
        self.assertFalse(ok)
        self.assertEqual(error, "Невірний номер картки — перевірте цифри")
        ok, _digits, error = self.growth.validate_card_number("4111111111111112")
        self.assertFalse(ok)
        self.assertEqual(error, "Невірний номер картки — перевірте цифри")
        self.assertTrue(self.growth._luhn_valid("4111111111111111"))
        self.assertFalse(self.growth._luhn_valid("4111111111111112"))

    def test_referral_and_refund_flows_enforce_luhn(self):
        self._reset_referral_pair()
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (REFERRER, 80, 80, 0, "2026-12-24 12:00"),
        )
        zeros = self.growth.request_referral_withdraw(REFERRER, "0000 0000 0000 0000")
        self.assertFalse(zeros.get("ok"))
        self.assertEqual(zeros.get("error"), "Невірний номер картки — перевірте цифри")
        typo = self.growth.request_referral_withdraw(REFERRER, "4111111111111112")
        self.assertFalse(typo.get("ok"))
        self.assertEqual(typo.get("error"), "Невірний номер картки — перевірте цифри")
        status, payload = self._user(
            "/api/referral-withdraw",
            REFERRER,
            method="POST",
            body={"user_id": REFERRER, "card_number": "4111 1111 1111 1112"},
        )
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("error"), "Невірний номер картки — перевірте цифри")
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["balance_uah"], 80.0)
        started = self.growth.start_referral_withdraw(REFERRER)
        self.assertTrue(started.get("ok"), started)
        self.sent.clear()
        chat_bad = self.growth.submit_referral_withdraw_card(REFERRER, "0000000000000000")
        self.assertFalse(chat_bad.get("ok"))
        self.assertTrue(chat_bad.get("retry"))
        self.assertEqual(chat_bad.get("error"), "Невірний номер картки — перевірте цифри")
        self.assertTrue(self.growth.get_referral_withdraw_awaiting(REFERRER))
        chat_ok = self.growth.submit_referral_withdraw_card(REFERRER, "4111 1111 1111 1111")
        self.assertTrue(chat_ok.get("ok"), chat_ok)
        self.assertIsNone(self.growth.get_referral_withdraw_awaiting(REFERRER))
        self.growth.reject_referral_withdraw(OWNER_ID, chat_ok["id"])

        self.growth.ensure_schema()
        old = (datetime.now() - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec("DELETE FROM orders WHERE id=?", ("REFUNDLUHN",))
        self.main.db_exec("DELETE FROM refund_requests WHERE order_id=?", ("REFUNDLUHN",))
        self.main.db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (REFUND_USER,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REFUNDLUHN", "refunduser", "60 UC", "pending", REFUND_USER, "51237711", old, "40"),
        )
        started_refund = self.growth.start_refund_request(REFUND_USER, "REFUNDLUHN")
        self.assertTrue(started_refund.get("ok"), started_refund)
        refund_zeros = self.growth.submit_refund_card(REFUND_USER, "0000 0000 0000 0000", username="refunduser")
        self.assertFalse(refund_zeros.get("ok"))
        self.assertTrue(refund_zeros.get("retry"))
        self.assertEqual(refund_zeros.get("error"), "Невірний номер картки — перевірте цифри")
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUNDLUHN")
        refund_typo = self.growth.submit_refund_card(REFUND_USER, "4111111111111112", username="refunduser")
        self.assertFalse(refund_typo.get("ok"))
        self.assertEqual(refund_typo.get("error"), "Невірний номер картки — перевірте цифри")
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUNDLUHN")
        refund_ok = self.growth.submit_refund_card(REFUND_USER, "5555 5555 5555 4444", username="refunduser")
        self.assertTrue(refund_ok.get("ok"), refund_ok)
        row = self.main.db_query_one("SELECT card_number FROM refund_requests WHERE order_id=?", ("REFUNDLUHN",))
        self.assertEqual(row[0], "5555555555554444")

    def test_referral_withdraw_validation_and_admin_actions(self):
        self._reset_referral_pair()
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (REFERRER, 40, 40, 0, "2026-12-24 12:00"),
        )
        low = self.growth.request_referral_withdraw(REFERRER, "4111111111111111")
        self.assertFalse(low.get("ok"))
        self.main.db_exec("UPDATE referral_balances SET balance_uah=?, total_earned_uah=? WHERE user_id=?", (80, 80, REFERRER))
        bad_card = self.growth.request_referral_withdraw(REFERRER, "1234 5678")
        self.assertFalse(bad_card.get("ok"))
        self.assertEqual(bad_card.get("error"), "Номер картки має містити 16 цифр")
        status, payload = self._user(
            "/api/referral-withdraw",
            REFERRER,
            method="POST",
            body={"user_id": REFERRER, "card_number": "4111-1111-1111-1111"},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("amount_uah"), 80.0)
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["balance_uah"], 0.0)
        withdraw_id = payload["id"]
        row = self.main.db_query_one("SELECT status, card_number FROM referral_withdrawals WHERE id=?", (withdraw_id,))
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], "4111111111111111")
        admin_msgs = [item for item in self.sent if item["chat_id"] == OWNER_ID and f"#{withdraw_id}" in item["text"]]
        self.assertTrue(admin_msgs, self.sent)
        self.assertIn("<code>4111 1111 1111 1111</code>", admin_msgs[-1]["text"])
        buttons = [btn.get("callback_data") for row_btn in (admin_msgs[-1].get("markup") or {}).get("inline_keyboard") or [] for btn in row_btn]
        self.assertIn(f"ref_withdraw_paid_{withdraw_id}", buttons)
        self.assertIn(f"ref_withdraw_reject_{withdraw_id}", buttons)
        duplicate = self.growth.request_referral_withdraw(REFERRER, "4111111111111111")
        self.assertFalse(duplicate.get("ok"))
        forbidden = self.growth.complete_referral_withdraw(OTHER_USER, withdraw_id)
        self.assertFalse(forbidden.get("ok"))
        paid = self.growth.complete_referral_withdraw(OWNER_ID, withdraw_id)
        self.assertTrue(paid.get("ok"), paid)
        paid_row = self.main.db_query_one("SELECT status FROM referral_withdrawals WHERE id=?", (withdraw_id,))
        self.assertEqual(paid_row[0], "paid")
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["total_withdrawn_uah"], 80.0)

        self.main.db_exec("UPDATE referral_balances SET balance_uah=?, total_earned_uah=? WHERE user_id=?", (60, 140, REFERRER))
        self.sent.clear()
        second = self.growth.request_referral_withdraw(REFERRER, "5555555555554444")
        self.assertTrue(second.get("ok"), second)
        rejected = self.growth.reject_referral_withdraw(OWNER_ID, second["id"])
        self.assertTrue(rejected.get("ok"), rejected)
        self.assertEqual(self.growth.get_referral_balance(REFERRER)["balance_uah"], 60.0)
        reject_row = self.main.db_query_one("SELECT status FROM referral_withdrawals WHERE id=?", (second["id"],))
        self.assertEqual(reject_row[0], "rejected")
        status, stats = self._user("/api/referral-stats?user_id=" + str(REFERRER), REFERRER)
        self.assertEqual(status, 200, stats)
        self.assertEqual(stats.get("invited_count"), 1)
        self.assertEqual(stats.get("min_withdraw_uah"), 50)
        self.assertTrue(stats.get("withdrawals"))
        admin_status, summary = self._admin("/api/admin/referral-summary")
        self.assertEqual(admin_status, 200, summary)
        self.assertTrue(summary.get("ok"), summary)
        self.assertIn("total_balance_uah", summary)
        self.assertIn("ready_to_withdraw_uah", summary)
        self.assertIn("ready_to_withdraw_count", summary)
        self.assertIn("min_withdraw_uah", summary)
        self.assertIsInstance(summary.get("referrers"), list)

    def _clear_referral_admin_tables(self):
        self.growth.init_growth_tables()
        for sql in (
            "DELETE FROM referrals",
            "DELETE FROM referral_balances",
            "DELETE FROM referral_earnings",
            "DELETE FROM referral_withdrawals",
        ):
            self.main.db_exec(sql)

    def test_referral_admin_summary_empty_db(self):
        self._clear_referral_admin_tables()
        self.growth.save_growth_settings({"referral_min_withdraw_uah": 50})
        summary = self.growth.get_referral_admin_summary()
        self.assertTrue(summary.get("ok"), summary)
        self.assertEqual(summary.get("total_balance_uah"), 0.0)
        self.assertEqual(summary.get("ready_to_withdraw_uah"), 0.0)
        self.assertEqual(summary.get("ready_to_withdraw_count"), 0)
        self.assertEqual(summary.get("min_withdraw_uah"), 50.0)
        self.assertEqual(summary.get("referrers"), [])
        status, payload = self._admin("/api/admin/referral-summary")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("referrers"), [])
        self.assertEqual(payload.get("total_balance_uah"), 0.0)

    def test_referral_admin_summary_referrers_reserve_and_sort(self):
        self._clear_referral_admin_tables()
        self.growth.save_growth_settings({"referral_min_withdraw_uah": 50})
        zero_ref = 880201
        ready_ref = 880202
        mid_ref = 880203
        balance_only = 880204
        withdrawn_only = 880205
        buyers = {
            zero_ref: (880211, 880212),
            ready_ref: (880213,),
            mid_ref: (880214, 880215, 880216),
        }
        for referrer_id, referred_ids in buyers.items():
            for referred_id in referred_ids:
                self.main.db_exec(
                    "INSERT OR IGNORE INTO referrals (referrer_id, referred_id, created_at) VALUES (?,?,?)",
                    (referrer_id, referred_id, "2026-12-24 10:00"),
                )
        self.main.db_exec("DELETE FROM orders WHERE id=?", ("REFADMIN1",))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REFADMIN1", "readyboss", "60 UC", "done", ready_ref, "51230001", "2026-12-24 12:00", "40"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (ready_ref, 80.126, 80.126, 0, "2026-12-24 12:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (mid_ref, 40, 40, 0, "2026-12-24 12:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (balance_only, 10, 10, 0, "2026-12-24 12:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (withdrawn_only, 0, 25, 25, "2026-12-24 12:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_earnings (order_id, referred_id, referrer_id, order_amount, margin_uah, reward_uah, owner_net_uah, created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("REFADMIN-EARN1", 880213, ready_ref, 40, 20, 8, 12, "2026-12-24 12:00"),
        )

        summary = self.growth.get_referral_admin_summary()
        self.assertTrue(summary.get("ok"), summary)
        referrers = summary.get("referrers") or []
        ids = [item["user_id"] for item in referrers]
        self.assertEqual(ids, [ready_ref, mid_ref, balance_only, zero_ref, withdrawn_only])

        by_id = {item["user_id"]: item for item in referrers}
        self.assertIn(zero_ref, by_id)
        self.assertEqual(by_id[zero_ref]["referred_count"], 2)
        self.assertEqual(by_id[zero_ref]["balance_uah"], 0.0)
        self.assertFalse(by_id[zero_ref]["ready_to_withdraw"])

        self.assertEqual(by_id[ready_ref]["username"], "readyboss")
        self.assertEqual(by_id[ready_ref]["display_name"], "readyboss")
        self.assertEqual(by_id[ready_ref]["referred_count"], 1)
        self.assertEqual(by_id[ready_ref]["paid_referrals_count"], 1)
        self.assertEqual(by_id[ready_ref]["balance_uah"], 80.13)
        self.assertTrue(by_id[ready_ref]["ready_to_withdraw"])

        self.assertEqual(by_id[mid_ref]["referred_count"], 3)
        self.assertEqual(by_id[mid_ref]["balance_uah"], 40.0)
        self.assertFalse(by_id[mid_ref]["ready_to_withdraw"])

        self.assertEqual(by_id[balance_only]["referred_count"], 0)
        self.assertEqual(by_id[balance_only]["balance_uah"], 10.0)
        self.assertEqual(by_id[withdrawn_only]["total_withdrawn_uah"], 25.0)
        self.assertEqual(by_id[withdrawn_only]["total_earned_uah"], 25.0)

        expected_total = round(80.13 + 40 + 10 + 0, 2)
        self.assertEqual(summary.get("total_balance_uah"), expected_total)
        db_total = self.main.db_query_one("SELECT COALESCE(SUM(balance_uah), 0) FROM referral_balances")
        self.assertEqual(summary.get("total_balance_uah"), round(float(db_total[0] or 0), 2))
        self.assertEqual(summary.get("ready_to_withdraw_uah"), 80.13)
        self.assertEqual(summary.get("ready_to_withdraw_count"), 1)
        self.assertEqual(summary.get("min_withdraw_uah"), 50.0)

        status, payload = self._admin("/api/admin/referral-summary")
        self.assertEqual(status, 200, payload)
        self.assertEqual([item["user_id"] for item in payload.get("referrers") or []], ids)
        self.assertEqual(payload.get("ready_to_withdraw_count"), 1)

    def test_order_delay_notice_sends_once_for_old_pending_orders(self):
        self.growth.ensure_schema()
        self.growth.save_growth_settings({
            "order_delay_notice_enabled": True,
            "order_delay_notice_min": 5,
            "order_delay_notice_text": self.growth.DEFAULT_ORDER_DELAY_NOTICE,
        })
        old = (datetime.now() - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
        young = (datetime.now() - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
        for oid in ("DELAYOLD1", "DELAYNEW1", "DELAYDONE1", "DELAYCAN1"):
            self.main.db_exec("DELETE FROM orders WHERE id=?", (oid,))
            self.main.db_exec("DELETE FROM order_delay_notices WHERE order_id=?", (oid,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("DELAYOLD1", "delayuser", "60 UC", "pending", DELAY_USER, "51238801", old, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("DELAYNEW1", "delayuser", "60 UC", "pending", DELAY_USER, "51238802", young, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("DELAYDONE1", "delayuser", "60 UC", "done", DELAY_USER, "51238803", old, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("DELAYCAN1", "delayuser", "60 UC", "canceled", DELAY_USER, "51238804", old, "40"),
        )
        self.sent.clear()
        first = self.growth.notify_delayed_orders()
        self.assertTrue(first.get("ok"), first)
        delay_msgs = [item for item in self.sent if item["chat_id"] == DELAY_USER]
        self.assertEqual(len(delay_msgs), 1, delay_msgs)
        self.assertIn("DELAYOLD1", delay_msgs[0]["text"])
        self.assertNotIn("DELAYNEW1", delay_msgs[0]["text"])
        markup = delay_msgs[0].get("markup") or {}
        buttons = [btn.get("callback_data") for row in markup.get("inline_keyboard") or [] for btn in row]
        self.assertIn("refund_req:DELAYOLD1", buttons)
        self.sent.clear()
        second = self.growth.notify_delayed_orders()
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(second.get("sent"), 0)
        self.assertFalse([item for item in self.sent if item["chat_id"] == DELAY_USER])
        notices = self.main.db_query("SELECT order_id FROM order_delay_notices WHERE user_id=?", (DELAY_USER,))
        notice_ids = {row[0] for row in notices}
        self.assertIn("DELAYOLD1", notice_ids)
        self.assertNotIn("DELAYNEW1", notice_ids)
        self.assertNotIn("DELAYDONE1", notice_ids)
        self.assertNotIn("DELAYCAN1", notice_ids)

    def test_order_delay_settings_validation_and_persistence(self):
        bad_delay = self.growth.save_growth_settings({"order_delay_notice_min": 0})
        self.assertFalse(bad_delay.get("ok"))
        bad_high = self.growth.save_growth_settings({"order_delay_notice_min": 121})
        self.assertFalse(bad_high.get("ok"))
        bad_text = self.growth.save_growth_settings({"order_delay_notice_text": "   "})
        self.assertFalse(bad_text.get("ok"))
        custom = "Замовлення {order_id} ще в роботі, трохи зачекай 🌸"
        saved = self.growth.save_growth_settings({
            "order_delay_notice_enabled": False,
            "order_delay_notice_min": 12,
            "order_delay_notice_text": custom,
        })
        self.assertTrue(saved.get("ok"), saved)
        settings = saved.get("settings") or {}
        self.assertEqual(settings.get("order_delay_notice_enabled"), 0)
        self.assertEqual(settings.get("order_delay_notice_min"), 12)
        self.assertEqual(settings.get("order_delay_notice_text"), custom)
        status, payload = self._admin(
            "/api/admin/growth-settings",
            method="POST",
            body={
                "order_delay_notice_enabled": True,
                "order_delay_notice_min": 5,
                "order_delay_notice_text": self.growth.DEFAULT_ORDER_DELAY_NOTICE,
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload["settings"]["order_delay_notice_enabled"], 1)
        self.assertEqual(payload["settings"]["order_delay_notice_min"], 5)
        self.growth.save_growth_settings({"order_delay_notice_enabled": False})
        skipped = self.growth.notify_delayed_orders()
        self.assertTrue(skipped.get("disabled"))
        self.growth.save_growth_settings({"order_delay_notice_enabled": True})

    def test_refund_request_card_validation_and_admin_completion(self):
        self.growth.ensure_schema()
        old = (datetime.now() - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
        for oid in ("REFUND1", "REFUNDDONE"):
            self.main.db_exec("DELETE FROM orders WHERE id=?", (oid,))
            self.main.db_exec("DELETE FROM refund_requests WHERE order_id=?", (oid,))
        self.main.db_exec("DELETE FROM refund_awaiting WHERE user_id=?", (REFUND_USER,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REFUND1", "refunduser", "60 UC", "pending", REFUND_USER, "51237701", old, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REFUNDDONE", "refunduser", "60 UC", "done", REFUND_USER, "51237702", old, "40"),
        )
        stolen = self.growth.start_refund_request(OTHER_USER, "REFUND1")
        self.assertFalse(stolen.get("ok"))
        done_order = self.growth.start_refund_request(REFUND_USER, "REFUNDDONE")
        self.assertFalse(done_order.get("ok"))
        self.sent.clear()
        started = self.growth.start_refund_request(REFUND_USER, "REFUND1")
        self.assertTrue(started.get("ok"), started)
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUND1")
        bad = self.growth.submit_refund_card(REFUND_USER, "1234 5678", username="refunduser")
        self.assertFalse(bad.get("ok"))
        self.assertTrue(bad.get("retry"))
        self.assertEqual(bad.get("error"), "Номер картки має містити 16 цифр")
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUND1")
        luhn_bad = self.growth.submit_refund_card(REFUND_USER, "4111111111111112", username="refunduser")
        self.assertFalse(luhn_bad.get("ok"))
        self.assertEqual(luhn_bad.get("error"), "Невірний номер картки — перевірте цифри")
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUND1")
        self.sent.clear()
        submitted = self.growth.submit_refund_card(REFUND_USER, "4111-1111-1111-1111", username="refunduser")
        self.assertTrue(submitted.get("ok"), submitted)
        self.assertIsNone(self.growth.get_refund_awaiting(REFUND_USER))
        row = self.main.db_query_one("SELECT status, card_number FROM refund_requests WHERE order_id=?", ("REFUND1",))
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], "4111111111111111")
        admin_msgs = [item for item in self.sent if item["chat_id"] == OWNER_ID]
        self.assertTrue(admin_msgs, self.sent)
        self.assertIn("<code>4111 1111 1111 1111</code>", admin_msgs[0]["text"])
        forbidden = self.growth.complete_refund(OTHER_USER, "REFUND1")
        self.assertFalse(forbidden.get("ok"))
        self.assertTrue(forbidden.get("forbidden"))
        self.sent.clear()
        done = self.growth.complete_refund(OWNER_ID, "REFUND1")
        self.assertTrue(done.get("ok"), done)
        self.assertFalse(done.get("already"))
        order = self.main.db_query_one("SELECT status FROM orders WHERE id=?", ("REFUND1",))
        self.assertEqual(order[0], "refunded")
        req = self.main.db_query_one("SELECT status FROM refund_requests WHERE order_id=?", ("REFUND1",))
        self.assertEqual(req[0], "done")
        customer_msgs = [item for item in self.sent if item["chat_id"] == REFUND_USER]
        self.assertEqual(len(customer_msgs), 1)
        self.assertIn("REFUND1", customer_msgs[0]["text"])
        self.sent.clear()
        again = self.growth.complete_refund(OWNER_ID, "REFUND1")
        self.assertTrue(again.get("ok"))
        self.assertTrue(again.get("already"))
        self.assertFalse([item for item in self.sent if item["chat_id"] == REFUND_USER])

    def test_admin_message_user_requires_token_and_sends_manager_button(self):
        status, payload = _http_json(
            f"{self.base}/api/admin/message-user",
            method="POST",
            body={"user_id": MSG_USER, "text": "Привіт"},
        )
        self.assertIn(status, (401, 403))
        self.assertFalse(payload.get("ok"))
        status, payload = _http_json(
            f"{self.base}/api/admin/message-user",
            method="POST",
            body={"user_id": MSG_USER, "text": "Привіт"},
            headers={"X-Admin-Token": "not-a-real-token"},
        )
        self.assertIn(status, (401, 403))
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"user_id": 0, "text": "Привіт"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"user_id": MSG_USER, "text": "   "},
        )
        self.assertEqual(status, 400)
        self.sent.clear()
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"user_id": MSG_USER, "text": "Напиши менеджеру, будь ласка", "order_id": "MSGORD1"},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
        self.assertEqual(len(msgs), 1, self.sent)
        self.assertIn("📩 Повідомлення від менеджера Nezuko UC Shop:", msgs[0]["text"])
        self.assertIn("Замовлення #MSGORD1", msgs[0]["text"])
        self.assertIn("Напиши менеджеру, будь ласка", msgs[0]["text"])
        buttons = [btn for row in (msgs[0].get("markup") or {}).get("inline_keyboard") or [] for btn in row]
        self.assertTrue(any(btn.get("url") == "https://t.me/Manager_Nezuko" for btn in buttons), buttons)
        self.assertTrue(any(btn.get("text") == "💬 Написати менеджеру" for btn in buttons), buttons)
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"user_id": BLOCKED_MSG_USER, "text": "Тест блокування"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        self.assertIn("заблокував", payload.get("error") or "")

    def _seed_done_order(self, order_id, completed_at):
        self.main.db_exec("DELETE FROM orders WHERE id=?", (order_id,))
        self.main.db_exec("DELETE FROM review_reminders WHERE order_id=?", (order_id,))
        try:
            self.main.db_exec("DELETE FROM reviews WHERE order_id=?", (order_id,))
        except Exception:
            pass
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
            (order_id, "reviewuser", "60 UC", "done", REVIEW_USER, "51236601", completed_at, completed_at, "40"),
        )

    def test_review_reminders_schedule_stop_and_skip_old_orders(self):
        self.growth.ensure_schema()
        self.growth.save_growth_settings({
            "review_reminder_enabled": True,
            "review_reminder_interval_min": 30,
            "review_reminder_max_count": 2,
        })
        now = datetime.now()
        completed_30 = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        completed_old = (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        self._seed_done_order("REV30", completed_30)
        self._seed_done_order("REVOLD", completed_old)
        self.sent.clear()
        first = self.growth.send_review_reminders(now=now)
        self.assertTrue(first.get("ok"), first)
        msgs = [item for item in self.sent if item["chat_id"] == REVIEW_USER and "REV30" in item["text"]]
        self.assertEqual(len(msgs), 1, self.sent)
        self.assertFalse([item for item in self.sent if "REVOLD" in item["text"]])
        buttons = [btn.get("callback_data") for row in (msgs[0].get("markup") or {}).get("inline_keyboard") or [] for btn in row]
        self.assertIn("rev_star:REV30:5", buttons)
        self.assertIn("rev_dismiss:REV30", buttons)
        row = self.main.db_query_one("SELECT reminders_sent FROM review_reminders WHERE order_id=?", ("REV30",))
        self.assertEqual(row[0], 1)

        self.sent.clear()
        again = self.growth.send_review_reminders(now=now + timedelta(minutes=10))
        self.assertEqual(again.get("sent"), 0)
        self.assertFalse([item for item in self.sent if "REV30" in item["text"]])

        self.sent.clear()
        second = self.growth.send_review_reminders(now=now + timedelta(minutes=30))
        self.assertTrue(second.get("ok"), second)
        second_msgs = [item for item in self.sent if "REV30" in item["text"]]
        self.assertEqual(len(second_msgs), 1, self.sent)
        row = self.main.db_query_one("SELECT reminders_sent FROM review_reminders WHERE order_id=?", ("REV30",))
        self.assertEqual(row[0], 2)

        self.sent.clear()
        third = self.growth.send_review_reminders(now=now + timedelta(minutes=70))
        self.assertTrue(third.get("ok"), third)
        self.assertFalse([item for item in self.sent if "REV30" in item["text"]])
        row = self.main.db_query_one("SELECT reminders_sent FROM review_reminders WHERE order_id=?", ("REV30",))
        self.assertEqual(row[0], 2)

        self._seed_done_order("REVDIS", completed_30)
        self.growth.send_review_reminders(now=now)
        dismissed = self.growth.dismiss_review_reminder(REVIEW_USER, "REVDIS")
        self.assertTrue(dismissed.get("ok"), dismissed)
        self.sent.clear()
        after_dismiss = self.growth.send_review_reminders(now=now + timedelta(minutes=30))
        self.assertFalse([item for item in self.sent if "REVDIS" in item["text"]])

        self._seed_done_order("REVHAS", completed_30)
        self.main.db_exec(
            "INSERT INTO reviews (user, text, order_id, rating, user_id) VALUES (?,?,?,?,?)",
            ("@reviewuser", "Все супер", "REVHAS", 5, REVIEW_USER),
        )
        self.sent.clear()
        reviewed = self.growth.send_review_reminders(now=now)
        self.assertFalse([item for item in self.sent if "REVHAS" in item["text"]])

    def test_growth_settings_require_admin(self):
        status, payload = _http_json(f"{self.base}/api/admin/growth-settings")
        self.assertIn(status, (401, 403))
        status, payload = self._admin("/api/admin/growth-settings")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload["settings"]["points_discount_cap_pct"], 15)

    def test_saved_player_ids_crud_autosave_and_last_order(self):
        self.growth.ensure_schema()
        self.main.db_exec("DELETE FROM saved_player_ids WHERE user_id=?", (SAVED_USER,))
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (SAVED_USER,))
        status, payload = _http_json(f"{self.base}/api/saved-players?user_id={SAVED_USER}")
        self.assertIn(status, (401, 403))
        status, payload = self._user(
            "/api/saved-players",
            SAVED_USER,
            method="POST",
            body={"user_id": SAVED_USER, "player_id": "51230001", "label": "Основа"},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload["players"][0]["player_id"], "51230001")
        self.assertEqual(payload["players"][0]["label"], "Основа")
        status, payload = self._user(
            "/api/saved-players",
            SAVED_USER,
            method="POST",
            body={"user_id": SAVED_USER, "player_id": "51230002", "label": "Твінк"},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(len(payload["players"]), 2)
        status, payload = self._user(
            "/api/saved-players",
            SAVED_USER,
            method="POST",
            body={"user_id": SAVED_USER, "player_id": "51230001", "label": "Друг"},
        )
        self.assertEqual(status, 200, payload)
        labels = {row["player_id"]: row["label"] for row in payload["players"]}
        self.assertEqual(labels["51230001"], "Друг")
        self.growth.autosave_player_id(SAVED_USER, "51230003")
        saved = self.growth.list_saved_players(SAVED_USER)
        ids = {row["player_id"] for row in saved["players"]}
        self.assertIn("51230003", ids)
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("LASTUC1", "saveduser", "60 UC - 40 грн", "done", SAVED_USER, "51230001", "2026-12-24 13:00:00", "40"),
        )
        status, payload = self._user(f"/api/saved-players?user_id={SAVED_USER}", SAVED_USER)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["last_order"]["pack"], "60 UC - 40 грн")
        self.assertEqual(payload["last_order"]["player_id"], "51230001")
        self.assertEqual(payload["last_order"]["amount"], "40")
        status, payload = self._user(
            "/api/saved-players/delete",
            SAVED_USER,
            method="POST",
            body={"user_id": SAVED_USER, "player_id": "51230002"},
        )
        self.assertEqual(status, 200, payload)
        ids = {row["player_id"] for row in payload["players"]}
        self.assertNotIn("51230002", ids)
        for extra in ("51230011", "51230012", "51230013", "51230014"):
            self.growth.save_player_id(SAVED_USER, extra, "ID")
        capped = self.growth.save_player_id(SAVED_USER, "51230099", "Зайвий")
        self.assertFalse(capped.get("ok"))

    def test_uc_bundle_calculator_optimal_combinations(self):
        packs = [
            {"pack": "60 UC - 40 грн", "uc": 60, "price": 40},
            {"pack": "325 UC - 195 грн", "uc": 325, "price": 195},
            {"pack": "660 UC - 389 грн", "uc": 660, "price": 389},
        ]
        exact = self.growth.solve_uc_bundle(60, packs)
        self.assertTrue(exact.get("ok"), exact)
        self.assertEqual(exact["total_uc"], 60)
        self.assertEqual(exact["total_price"], 40)
        self.assertEqual(exact["pack_keys"], ["60 UC - 40 грн"])
        over = self.growth.solve_uc_bundle(720, packs)
        self.assertTrue(over.get("ok"), over)
        self.assertGreaterEqual(over["total_uc"], 720)
        self.assertEqual(over["total_price"], 429)
        self.assertEqual(sorted(over["pack_keys"]), ["60 UC - 40 грн", "660 UC - 389 грн"])
        two_small = self.growth.solve_uc_bundle(120, packs)
        self.assertTrue(two_small.get("ok"), two_small)
        self.assertEqual(two_small["total_price"], 80)
        self.assertEqual(two_small["pack_keys"], ["60 UC - 40 грн", "60 UC - 40 грн"])
        bad = self.growth.solve_uc_bundle(0, packs)
        self.assertFalse(bad.get("ok"))
        status, payload = _http_json(f"{self.base}/api/uc-bundle?target=60")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertGreaterEqual(payload.get("total_uc"), 60)

    def test_gift_order_metadata_does_not_break_regular_orders(self):
        self.growth.ensure_schema()
        self.main.db_exec("DELETE FROM orders WHERE id IN ('GIFTORD1','REGORD1')")
        self.main.db_exec("DELETE FROM order_gifts WHERE order_id IN ('GIFTORD1','REGORD1')")
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REGORD1", "giftuser", "60 UC - 40 грн", "pending", GIFT_USER, "51231111", "2026-12-24 14:00:00", "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("GIFTORD1", "giftuser", "60 UC - 40 грн", "pending", GIFT_USER, "51232222", "2026-12-24 14:05:00", "40"),
        )
        self.growth.save_order_gift("GIFTORD1", "З днем народження, бро!")
        regular = self.growth.attach_gifts_to_orders([{"id": "REGORD1", "pack": "60 UC - 40 грн"}])[0]
        gifted = self.growth.attach_gifts_to_orders([{"id": "GIFTORD1", "pack": "60 UC - 40 грн"}])[0]
        self.assertEqual(regular["is_gift"], 0)
        self.assertEqual(regular["gift_note"], "")
        self.assertEqual(gifted["is_gift"], 1)
        self.assertEqual(gifted["gift_note"], "З днем народження, бро!")
        lines = self.growth.gift_admin_lines("GIFTORD1", "51232222")
        self.assertIn("ПОДАРУНОК", lines)
        self.assertIn("51232222", lines)
        self.assertIn("З днем народження, бро!", lines)
        self.assertEqual(self.growth.gift_admin_lines("REGORD1", "51231111"), "")
        status, payload = self._user(f"/api/all-orders?user_id={GIFT_USER}", GIFT_USER)
        self.assertEqual(status, 200, payload)
        by_id = {row["id"]: row for row in payload.get("orders") or []}
        self.assertEqual(by_id["REGORD1"]["is_gift"], 0)
        self.assertEqual(by_id["GIFTORD1"]["is_gift"], 1)
        self.assertEqual(by_id["GIFTORD1"]["player_id"], "51232222")
        price = self.main.get_effective_price("60 UC - 40 грн")
        status, payload = self._user(
            "/api/submit-order",
            GIFT_USER,
            method="POST",
            body={
                "user_id": GIFT_USER,
                "username": "giftuser",
                "pack": "60 UC - 40 грн",
                "player_id": "51231111",
                "recipient_player_id": "51233333",
                "buyer_player_id": "51231111",
                "is_gift": True,
                "gift_note": "Для тебе",
                "amount": price,
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        gift_row = self.growth.get_order_gift(payload["order_id"])
        self.assertTrue(gift_row)
        self.assertEqual(gift_row["gift_note"], "Для тебе")
        order = self.main.db_query_one("SELECT player_id FROM orders WHERE id=?", (payload["order_id"],))
        self.assertEqual(order[0], "51233333")
        saved = self.growth.list_saved_players(GIFT_USER)
        saved_ids = {row["player_id"] for row in saved["players"]}
        self.assertNotIn("51233333", saved_ids)

    def test_live_feed_real_done_orders_only_and_anonymized(self):
        self.growth.ensure_schema()
        snapshot = self.main.db_query(
            "SELECT id, user, pack, status, chat_id, player_id, created_at, completed_at, amount FROM orders WHERE status='done'"
        )
        self.main.db_exec("DELETE FROM orders WHERE status='done'")
        empty = self.growth.get_live_feed()
        self.assertTrue(empty.get("ok"), empty)
        self.assertEqual(empty.get("items"), [])
        self.assertEqual(empty.get("total_done_orders"), 0)
        status, payload = _http_json(f"{self.base}/api/live-feed")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("items"), [])
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
            ("FEEDPEND", "feeduser", "60 UC - 40 грн", "pending", FEED_USER, "51234444", "2026-12-24 10:00:00", "", "40"),
        )
        still_empty = self.growth.get_live_feed()
        self.assertEqual(still_empty.get("items"), [])
        done_at = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
            ("FEEDDONE", "feeduser", "660 UC - 389 грн", "done", FEED_USER, "51234444", done_at, done_at, "389"),
        )
        self.main.db_exec(
            "INSERT INTO reviews (user, text, order_id, rating, user_id) VALUES (?,?,?,?,?)",
            ("@feeduser", "Супер сервіс", "FEEDDONE", 5, FEED_USER),
        )
        feed = self.growth.get_live_feed()
        self.assertTrue(feed.get("items"), feed)
        blob = json.dumps(feed, ensure_ascii=False)
        self.assertNotIn("feeduser", blob)
        self.assertNotIn("51234444", blob)
        self.assertNotIn(str(FEED_USER), blob)
        self.assertNotIn("@feeduser", blob)
        for item in feed["items"]:
            self.assertEqual(set(item.keys()), set(self.growth.LIVE_FEED_ALLOWED_KEYS))
            self.assertNotIn("player_id", item)
            self.assertNotIn("user_id", item)
            self.assertNotIn("username", item)
            self.assertNotIn("chat_id", item)
        self.assertGreaterEqual(feed["total_done_orders"], 1)
        self.assertGreaterEqual(feed["avg_rating"], 5)
        status, payload = _http_json(f"{self.base}/api/live-feed")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("items"))
        self.main.db_exec("DELETE FROM orders WHERE id IN ('FEEDPEND','FEEDDONE')")
        self.main.db_exec("DELETE FROM reviews WHERE order_id=?", ("FEEDDONE",))
        for row in snapshot:
            self.main.db_exec(
                "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
                row,
            )

    def test_price_drop_alerts_threshold_cooldown_and_new_rp(self):
        self.growth.ensure_schema()
        pack = "60 UC - 40 грн"
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (ALERT_USER,))
        self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (pack,))
        status, payload = self._user(
            "/api/price-alerts/toggle",
            ALERT_USER,
            method="POST",
            body={"user_id": ALERT_USER, "alert_type": "price_drop", "pack_key": pack},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("active"), payload)
        status, payload = self._user(f"/api/price-alerts?user_id={ALERT_USER}", ALERT_USER)
        self.assertEqual(status, 200, payload)
        self.assertTrue(any(a["pack_key"] == pack for a in payload.get("alerts") or []))
        status, payload = self._user(
            "/api/price-alerts/toggle",
            ALERT_USER,
            method="POST",
            body={"user_id": ALERT_USER, "alert_type": "new_rp", "pack_key": "new_rp"},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("active"), payload)
        baseline = self.main.get_effective_price(pack)
        self.growth.save_growth_settings({"price_drop_alert_min_uah": 10})
        small_drop = max(1, int(baseline) - 5)
        self.sent.clear()
        skipped = self.growth.check_and_notify_price_drops({pack: small_drop})
        self.assertEqual(skipped.get("notified"), 0)
        self.assertFalse([item for item in self.sent if item["chat_id"] == ALERT_USER])
        big_drop = max(1, int(baseline) - 15)
        self.sent.clear()
        now = datetime.now()
        notified = self.growth.check_and_notify_price_drops({pack: big_drop}, now=now)
        self.assertGreaterEqual(notified.get("notified"), 1)
        msgs = [item for item in self.sent if item["chat_id"] == ALERT_USER]
        self.assertTrue(msgs, self.sent)
        self.assertIn("знизилась", msgs[0]["text"])
        self.assertIn("Mini App", msgs[0]["text"])
        self.sent.clear()
        cooldown = self.growth.check_and_notify_price_drops({pack: max(1, big_drop - 20)}, now=now + timedelta(hours=2))
        self.assertEqual(cooldown.get("notified"), 0)
        self.assertFalse([item for item in self.sent if item["chat_id"] == ALERT_USER])
        status, payload = _http_json(
            f"{self.base}/api/admin/notify-new-rp",
            method="POST",
            body={"text": "Новий RP вже тут"},
        )
        self.assertIn(status, (401, 403))
        self.sent.clear()
        status, payload = self._admin("/api/admin/notify-new-rp", method="POST", body={"text": "Новий RP вже тут"})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        rp_msgs = [item for item in self.sent if item["chat_id"] == ALERT_USER]
        self.assertTrue(rp_msgs, self.sent)
        self.assertIn("Новий RP вже тут", rp_msgs[0]["text"])
        status, payload = self._admin("/api/admin/price-alerts")
        self.assertEqual(status, 200, payload)
        self.assertGreaterEqual(payload.get("new_rp"), 1)
        self.assertGreaterEqual(payload.get("price_drop"), 1)

    def test_growth_schema_bigint_on_postgres(self):
        import db_compat
        original = db_compat.USE_POSTGRES
        try:
            db_compat.USE_POSTGRES = True
            self.assertEqual(self.growth._growth_id_type(), "BIGINT")
        finally:
            db_compat.USE_POSTGRES = original
        source = Path(self.growth.__file__).read_text(encoding="utf-8")
        self.assertIn("saved_player_ids", source)
        self.assertIn("price_alerts", source)
        self.assertIn("order_gifts", source)
        self.assertIn("user_id {id_type}", source)


if __name__ == "__main__":
    unittest.main()
