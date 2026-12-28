#!/usr/bin/env python3
"""Owner wallet alerts and nightly reports (isolated DB, no network)."""
from __future__ import annotations

import base64
import os
import sqlite3
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fragment_delivery as fd
import growth_features
import owner_alerts as oa

OWNER = 1440236609
ADDRESS = "UQ" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3"
SEED = " ".join(f"secretword{i}" for i in range(24))
KYIV = ZoneInfo("Europe/Kyiv")


class OwnerAlertsTests(unittest.TestCase):
    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
            CREATE TABLE orders (
                id TEXT PRIMARY KEY, user TEXT, pack TEXT, status TEXT, chat_id INTEGER,
                player_id TEXT, created_at TEXT, completed_at TEXT, amount TEXT, payment TEXT,
                payment_bank TEXT, payment_card_id TEXT, payment_method TEXT,
                crypto_currency TEXT, monobank_tx_id TEXT,
                payment_verified INTEGER DEFAULT 0, refunded INTEGER DEFAULT 0
            );
            CREATE TABLE user_profile (user_id INTEGER PRIMARY KEY, first_seen TEXT);
        """)
        fd.ensure_schema(self.conn, lambda c, sql: c.execute(sql))
        self.conn.commit()
        self.old_ctx = dict(oa._ctx)
        self.old_fd = dict(fd._ctx)
        oa._ctx.clear()
        oa.configure(
            db_exec=self.execute,
            db_query=lambda sql, p=(): self.conn.execute(sql, p).fetchall(),
            db_query_one=lambda sql, p=(): self.conn.execute(sql, p).fetchone(),
            set_setting=self.set_setting,
            owner_id=OWNER,
        )
        fd.configure(
            db_exec=self.execute,
            db_query=lambda sql, p=(): self.conn.execute(sql, p).fetchall(),
            db_query_one=lambda sql, p=(): self.conn.execute(sql, p).fetchone(),
            get_setting=self.get_setting,
            set_setting=self.set_setting,
            now=lambda: "2026-12-28 12:00:00",
        )
        self.env = patch.dict(os.environ, {
            "OWNER_ID": str(OWNER),
            "FRAGMENT_PROVIDER": "fragment_space",
            "FRAGMENT_WALLET_ADDRESS": ADDRESS,
            "FRAGMENT_WALLET_SEED": SEED,
            "FRAGMENT_AUTO_DELIVERY_ENABLED": "1",
        })
        self.env.start()
        self.bal = {"ton": 0.7, "usdt": 0.25, "address": ADDRESS}
        self.balance_patch = patch.object(fd, "wallet_balances", side_effect=lambda **kw: self.bal)
        self.balance = self.balance_patch.start()
        self.sent = []
        self.send_ok = True

        def send(chat_id, text, **kwargs):
            if not self.send_ok:
                return False, "failed", "error"
            self.sent.append((chat_id, text))
            return True, "sent", ""

        self.send_patch = patch.object(growth_features, "send_telegram_message", side_effect=send)
        self.send_patch.start()
        self.margin_patch = patch.object(
            growth_features, "compute_order_margin_uah",
            side_effect=lambda amount, item_name=None: (round(float(amount) * 0.2, 2), "fallback"),
        )
        self.margin = self.margin_patch.start()
        self.now = datetime(2026, 12, 28, 23, 0, tzinfo=KYIV)
        oa._last_wallet_check = None
        oa._report_retry_at = 0.0

    def tearDown(self):
        self.margin_patch.stop()
        self.send_patch.stop()
        self.balance_patch.stop()
        self.env.stop()
        oa._ctx.clear()
        oa._ctx.update(self.old_ctx)
        fd._ctx.clear()
        fd._ctx.update(self.old_fd)
        oa._last_wallet_check = None
        oa._report_retry_at = 0.0
        self.conn.close()
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def execute(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur

    def set_setting(self, key, value):
        self.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?,?,?)",
                     (key, str(value), ""))

    def get_setting(self, key, default=""):
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def order(self, oid, status="done", amount="100", kyiv=None, **fields):
        kyiv = kyiv or datetime(2026, 12, 28, 12, 0, tzinfo=KYIV)
        stored = kyiv.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        data = {
            "id": oid, "pack": "60 UC - 40 грн", "status": status,
            "created_at": stored, "completed_at": stored if status == "done" else None,
            "amount": amount,
        }
        data.update(fields)
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        self.execute(f"INSERT INTO orders ({cols}) VALUES ({marks})", tuple(data.values()))

    def delivery(self, oid, status, kyiv=None):
        kyiv = kyiv or datetime(2026, 12, 28, 12, 0, tzinfo=KYIV)
        stored = kyiv.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.execute(
            "INSERT INTO fragment_deliveries (order_id, status, created_at, updated_at) VALUES (?,?,?,?)",
            (oid, status, stored, stored),
        )

    def test_alert_sends_once_when_low(self):
        self.assertEqual(oa.check_wallet(self.now), "alerted")
        self.assertEqual(len(self.sent), 1)
        chat, text = self.sent[0]
        self.assertEqual(chat, OWNER)
        self.assertIn("0.7", text)
        self.assertIn("0.25", text)
        self.assertIn(ADDRESS, text)
        self.assertIn("Поповніть", text)
        self.assertTrue(self.get_setting("wallet_alert_state"))

    def test_no_repeat_until_twelve_hour_reminder(self):
        oa.check_wallet(self.now)
        for minutes in (10, 60, 11 * 60 + 59):
            self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=minutes)), "unchanged")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(oa.check_wallet(self.now + timedelta(hours=12)), "reminded")
        self.assertEqual(len(self.sent), 2)
        oa.check_wallet(self.now + timedelta(hours=13))
        self.assertEqual(len(self.sent), 2)

    def test_recovery_message_and_new_low_alert(self):
        oa.check_wallet(self.now)
        self.bal = {"ton": 3, "usdt": 2, "address": ADDRESS}
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=10)), "recovered")
        self.assertIn("Гаманець поповнено", self.sent[-1][1])
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=20)), "ok")
        self.assertEqual(len(self.sent), 2)
        self.bal = {"ton": 1.4, "usdt": 2, "address": ADDRESS}
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=30)), "alerted")
        self.assertEqual(len(self.sent), 3)

    def test_no_alert_on_fetch_failure(self):
        self.bal = None
        self.assertEqual(oa.check_wallet(self.now), "unavailable")
        self.balance.side_effect = RuntimeError("network")
        self.assertEqual(oa.check_wallet(self.now), "unavailable")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.get_setting("wallet_alert_state"), "")

    def test_fetch_failure_does_not_reset_low_state(self):
        oa.check_wallet(self.now)
        self.bal = None
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=10)), "unavailable")
        self.bal = {"ton": 0.5, "usdt": 0, "address": ADDRESS}
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=20)), "unchanged")
        self.assertEqual(len(self.sent), 1)

    def test_disabled_or_unconfigured_skips_balance_check(self):
        fd.set_enabled(False)
        self.assertEqual(oa.check_wallet(self.now), "disabled")
        fd.set_enabled(True)
        with patch.dict(os.environ, {"FRAGMENT_WALLET_ADDRESS": ""}):
            self.assertEqual(oa.check_wallet(self.now), "disabled")
        oa.save_settings({"wallet_alert_enabled": False})
        self.assertEqual(oa.check_wallet(self.now), "disabled")
        self.balance.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_configurable_threshold_and_fragment_minimum(self):
        self.bal = {"ton": 2, "usdt": 0, "address": ADDRESS}
        self.assertEqual(oa.check_wallet(self.now), "ok")
        oa.save_settings({"wallet_alert_threshold": 2.5})
        self.assertEqual(oa.check_wallet(self.now), "alerted")
        oa.save_settings({"wallet_alert_threshold": 0})
        self.bal = {"ton": 0.9, "usdt": 10, "address": ADDRESS}
        self.assertEqual(oa.check_wallet(self.now + timedelta(minutes=1)), "unchanged")
        with self.assertRaises(ValueError):
            oa.save_settings({"wallet_alert_threshold": "nan"})
        with self.assertRaises(ValueError):
            oa.save_settings({"wallet_alert_enabled": False, "wallet_alert_threshold": -1})
        self.assertTrue(oa.settings()["wallet_alert_enabled"])

    def test_failed_send_is_retried(self):
        self.send_ok = False
        self.assertEqual(oa.check_wallet(self.now), "send_failed")
        self.send_ok = True
        self.assertEqual(oa.check_wallet(self.now), "alerted")

    def test_messages_never_include_seed(self):
        encoded = base64.b64encode(SEED.encode()).decode()
        oa.check_wallet(self.now)
        self.bal = {"ton": 5, "usdt": 1, "address": ADDRESS}
        oa.check_wallet(self.now + timedelta(minutes=10))
        oa.send_daily_report(self.now)
        self.assertEqual(len(self.sent), 3)

        # Even if the public address setting is misconfigured, never forward a seed.
        with patch.dict(os.environ, {"FRAGMENT_WALLET_ADDRESS": SEED}):
            self.bal = {"ton": 0.1, "usdt": 0, "address": SEED}
            oa.check_wallet(self.now + timedelta(minutes=20))
            oa.build_daily_report(self.now)
        for chat, text in self.sent:
            self.assertEqual(chat, OWNER)
            self.assertNotIn(SEED, text)
            self.assertNotIn(encoded, text)
            self.assertNotIn("secretword", text)
            self.assertNotIn("FRAGMENT_WALLET_SEED", text)
        self.assertNotIn(SEED, self.get_setting("wallet_alert_state"))

    def test_report_counts_and_excludes_tests(self):
        self.order("A1", amount="100", payment_bank="Monobank", payment_card_id="monobank")
        self.order("A2", amount="200", payment_method="crypto_gram", crypto_currency="GRAM")
        self.order("A3", status="pending", amount="50", payment_verified=1,
                   payment_method="crypto_usdt_ton", crypto_currency="USDT")
        self.order("A4", status="pending", amount="999")
        self.order("A5", status="canceled", amount="999", payment_verified=1)
        self.order("A6", status="refunded", amount="999")
        self.order("A7", status="done", amount="999", refunded=1)
        self.order("A8", status="done", amount="0", payment="bonus")
        self.order("TEST-ORDER", amount="999")
        self.order("OLD", amount="999", kyiv=datetime(2026, 12, 27, 23, 59, tzinfo=KYIV))
        # 00:30 Kyiv is still the previous day in UTC.
        self.order("EARLY", amount="25", kyiv=datetime(2026, 12, 28, 0, 30, tzinfo=KYIV),
                   payment_method="referral")
        self.order("NEXT", amount="999", kyiv=datetime(2026, 12, 29, 0, 0, tzinfo=KYIV))

        self.delivery("A1", "delivered")
        self.delivery("A2", "delivered")
        self.delivery("A3", "failed")
        self.delivery("A9", "manual")
        self.delivery("TEST-1", "delivered")
        self.delivery("TEST-2", "failed")
        self.delivery("TEST-3", "manual")
        self.delivery("OLD", "delivered", kyiv=datetime(2026, 12, 27, 12, 0, tzinfo=KYIV))

        self.execute("INSERT INTO user_profile VALUES (1, '2026-12-27 22:30:00')")
        self.execute("INSERT INTO user_profile VALUES (2, '2026-12-27 21:30:00')")
        self.execute("INSERT INTO user_profile VALUES (3, '2026-12-28 10:00:00')")

        text = oa.build_daily_report(self.now)
        self.assertIn("28.12.2026", text)
        self.assertIn("Оплачені / виконані замовлення: 4", text)
        self.assertIn("Виконано: 3 · ще не виконано: 1", text)
        self.assertIn("Виручка: 375 грн", text)
        self.assertIn("Прибуток (приблизно): 75 грн", text)
        self.assertIn("Monobank: 1 — 100 грн", text)
        self.assertIn("GRAM (TON): 1 — 200 грн", text)
        self.assertIn("USDT (TON): 1 — 50 грн", text)
        self.assertIn("Реферальний баланс: 1 — 25 грн", text)
        self.assertIn("✅ Видано: 2", text)
        self.assertIn("❌ Помилки: 1", text)
        self.assertIn("🖐 Ручна видача: 1", text)
        self.assertIn("Нові користувачі: 2", text)
        self.assertIn("GRAM: 0.7", text)
        self.assertNotIn("TEST-", text)

    def test_report_when_balance_unavailable(self):
        self.bal = None
        text = oa.build_daily_report(self.now)
        self.assertIn("не вдалося перевірити", text)
        self.assertIn("Оплачені / виконані замовлення: 0", text)

    def test_report_sends_once_per_kyiv_day(self):
        before = datetime(2026, 12, 28, 20, 59, tzinfo=timezone.utc)  # 22:59 Kyiv
        due = datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc)      # 23:00 Kyiv
        self.assertEqual(oa.send_daily_report(before), "not_due")
        self.assertEqual(oa.send_daily_report(due), "sent")
        self.assertEqual(self.get_setting("owner_daily_report_last_date"), "2026-12-28")

        # Simulate a restart: in-memory scheduling state is lost, DB state remains.
        oa._last_wallet_check = None
        oa._report_retry_at = 0
        self.assertEqual(oa.send_daily_report(due + timedelta(minutes=30)), "already_sent")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], OWNER)

        self.assertEqual(oa.send_daily_report(due + timedelta(hours=2)), "not_due")
        self.assertEqual(oa.send_daily_report(due + timedelta(days=1)), "sent")
        self.assertEqual(len(self.sent), 2)

    def test_report_summer_time_and_disabled(self):
        summer_before = datetime(2026, 7, 10, 19, 59, tzinfo=timezone.utc)
        summer_due = datetime(2026, 7, 10, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(oa.send_daily_report(summer_before), "not_due")
        oa.save_settings({"daily_report_enabled": False})
        self.assertEqual(oa.send_daily_report(summer_due), "disabled")
        oa.save_settings({"daily_report_enabled": True})
        self.assertEqual(oa.send_daily_report(summer_due), "sent")

    def test_report_retries_after_send_failure(self):
        self.send_ok = False
        self.assertEqual(oa.send_daily_report(self.now), "send_failed")
        self.assertNotEqual(self.get_setting("owner_daily_report_last_date"), "2026-12-28")
        self.send_ok = True
        self.assertEqual(oa.send_daily_report(self.now + timedelta(minutes=5)), "sent")
        self.assertEqual(len(self.sent), 1)

    def test_scheduler_checks_wallet_every_ten_minutes(self):
        morning = datetime(2026, 12, 28, 10, 0, tzinfo=KYIV)
        with patch.object(oa.time, "monotonic", return_value=1000):
            oa.tick(morning)
        with patch.object(oa.time, "monotonic", return_value=1300):
            oa.tick(morning)
        self.assertEqual(self.balance.call_count, 1)
        with patch.object(oa.time, "monotonic", return_value=1600):
            oa.tick(morning)
        self.assertEqual(self.balance.call_count, 2)

    def test_insufficient_delivery_failure_triggers_check(self):
        calls = []
        fd.configure(on_insufficient_balance=lambda: calls.append(1),
                     notify_admin=lambda text: None)
        self.order("D1", status="pending", pack="⭐ 100 Зірок Telegram", player_id="buyer_name")
        self.order("D2", status="pending", pack="⭐ 100 Зірок Telegram", player_id="buyer_name")
        with patch.object(fd, "_estimate_cost_ton", return_value=0.5), \
             patch.object(fd, "_buy", side_effect=fd.ProviderError("INSUFFICIENT_BALANCE", insufficient=True)):
            result = fd.deliver_order("D1")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(calls, [1])
        with patch.object(fd, "_estimate_cost_ton", return_value=0.5), \
             patch.object(fd, "_buy", side_effect=fd.ProviderError("USER_NOT_FOUND")):
            fd.deliver_order("D2")
        self.assertEqual(calls, [1])

        with patch.object(fd, "_estimate_cost_ton", return_value=0.5), \
             patch.object(fd, "_buy", side_effect=fd.ProviderError(
                 "Fragment: failed (USDT balance is 0, required 0.75)", async_insufficient_usdt=True)):
            fd.admin_test_send("buyer_name", "stars", 50)
        self.assertEqual(calls, [1, 1])

    def test_immediate_check_uses_fresh_balance(self):
        class ImmediateThread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                self.target()

        with patch.object(oa.threading, "Thread", ImmediateThread):
            oa.on_insufficient_balance()
        self.balance.assert_called_once_with(force=True)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Остання видача", self.sent[0][1])

    def test_settings_default_on(self):
        self.assertEqual(oa.settings(), {
            "wallet_alert_enabled": True,
            "wallet_alert_threshold": 1.5,
            "daily_report_enabled": True,
        })


if __name__ == "__main__":
    unittest.main()
