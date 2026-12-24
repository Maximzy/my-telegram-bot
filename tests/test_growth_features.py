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

    def test_referral_reward_only_after_paid_order(self):
        self.main.db_exec("DELETE FROM referrals WHERE referred_id=?", (BUYER,))
        self.main.db_exec("DELETE FROM referral_rewards WHERE referred_id=?", (BUYER,))
        self.main.db_exec("DELETE FROM ref_discounts WHERE user_id=?", (REFERRER,))
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (BUYER,))
        self.main.db_exec("DELETE FROM order_growth_rewards WHERE order_id=?", ("REFPAID1",))
        self.main.db_exec(
            "INSERT OR IGNORE INTO referrals (referrer_id, referred_id, created_at) VALUES (?,?,?)",
            (REFERRER, BUYER, "2026-12-24 10:00"),
        )
        awarded = self.growth.award_referral_for_paid_order(BUYER)
        self.assertFalse(awarded)
        discounts = self.main.db_query("SELECT id FROM ref_discounts WHERE user_id=?", (REFERRER,))
        self.assertFalse(discounts)
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("REFPAID1", "buyer", "60 UC", "done", BUYER, "51239999", "2026-12-24 12:00", "40"),
        )
        awarded = self.growth.award_referral_for_paid_order(BUYER, order_id="REFPAID1")
        self.assertTrue(awarded)
        discounts = self.main.db_query("SELECT id FROM ref_discounts WHERE user_id=?", (REFERRER,))
        self.assertEqual(len(discounts), 1)
        again = self.growth.award_referral_for_paid_order(BUYER, order_id="REFPAID1")
        self.assertFalse(again)

    def test_growth_settings_require_admin(self):
        status, payload = _http_json(f"{self.base}/api/admin/growth-settings")
        self.assertIn(status, (401, 403))
        status, payload = self._admin("/api/admin/growth-settings")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload["settings"]["points_discount_cap_pct"], 15)


if __name__ == "__main__":
    unittest.main()
