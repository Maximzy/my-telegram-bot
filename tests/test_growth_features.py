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
        self.assertEqual(self.growth.get_refund_awaiting(REFUND_USER), "REFUND1")
        self.sent.clear()
        submitted = self.growth.submit_refund_card(REFUND_USER, "1234-5678-9012-3456", username="refunduser")
        self.assertTrue(submitted.get("ok"), submitted)
        self.assertIsNone(self.growth.get_refund_awaiting(REFUND_USER))
        row = self.main.db_query_one("SELECT status, card_number FROM refund_requests WHERE order_id=?", ("REFUND1",))
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], "1234567890123456")
        admin_msgs = [item for item in self.sent if item["chat_id"] == OWNER_ID]
        self.assertTrue(admin_msgs, self.sent)
        self.assertIn("<code>1234 5678 9012 3456</code>", admin_msgs[0]["text"])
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


if __name__ == "__main__":
    unittest.main()
