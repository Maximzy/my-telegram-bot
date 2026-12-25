#!/usr/bin/env python3
"""Referral checkout, renewal reminders, win-back, Happy Hours, deep links, segments."""
from __future__ import annotations

import json
import os
import re
import subprocess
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
from db_compat import _adapt_sql  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
BUYER = 882001
REF_USER = 882002
VIP_USER = 882003
PREM_USER = 882004
DORMANT_USER = 882005
ACTIVE_USER = 882006
CART_USER = 882007
ALERT_USER = 882008
UTM_USER = 882009
PRIME_USER = 882010
BANNED_USER = 882011
RACE_USER = 882012
UC_PACK = "60 UC - 40 грн"
PREM_3 = "Telegram Premium 3 міс"
PREM_6 = "Telegram Premium 6 міс"
PREM_12 = "Telegram Premium 12 міс"
PRIME_PACK = "👑 Prime 1 Місяць - 45 грн"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Ret", "username": "retuser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEret",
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


class RetentionFeatureTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    plus = None
    token = None
    sent = None
    api_calls = None
    channel_fail = False

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["GROWTH_SYNC_BROADCAST"] = "1"
        os.environ["DATA_DIR"] = "/tmp/nezuko-retention-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod
        import shop_plus as plus_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.plus = plus_mod
        cls.sent = []
        cls.api_calls = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            return True, "sent", ""

        def fake_api(method, payload):
            cls.api_calls.append({"method": method, "payload": payload})
            if method == "sendMessage" and cls.channel_fail:
                return {"ok": False, "description": "Bad Request: need administrator rights in the channel chat"}
            return {"ok": True, "result": {"message_id": 1}}

        growth_mod.configure(telegram_sender=fake_sender, owner_id=OWNER_ID)
        plus_mod.configure(
            telegram_sender=fake_sender,
            telegram_api=fake_api,
            get_miniapp_url=lambda: "https://example.test/app",
            notify_price_drops_now=main_mod.notify_price_drops_now,
            notify_happy_hour_subscribers=growth_mod.notify_happy_hour_price_subscribers,
        )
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
        type(self).channel_fail = False
        self.plus.stop_happy_hour()
        self.main.invalidate_prices_cache()
        self.sent.clear()
        self.api_calls.clear()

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

    def _set_balance(self, user_id, amount):
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (user_id, amount, amount, 0, self.main.created_at_now()),
        )

    def _submit_uc(self, user_id, extra=None):
        price = self.main.get_effective_price(UC_PACK)
        body = {
            "user_id": user_id,
            "username": "retuser",
            "pack": UC_PACK,
            "player_id": "51238801",
            "player_nick": "Ret",
            "amount": price,
        }
        if extra:
            body.update(extra)
        return self._user("/api/submit-order", user_id, method="POST", body=body)

    def test_referral_partial_and_full_checkout_and_cancel_refund(self):
        self._set_balance(REF_USER, 15)
        status, payload = self._submit_uc(REF_USER, {"use_referral_balance": True, "referral_uah": 15})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(float(payload.get("referral_paid_uah") or 0), 15)
        self.assertEqual(float(payload.get("final_price") or 0), float(self.main.get_effective_price(UC_PACK)) - 15)
        self.assertFalse(payload.get("fully_covered_by_referral"))
        bal = self.growth.get_referral_balance(REF_USER)["balance_uah"]
        self.assertEqual(bal, 0)
        order_id = payload["order_id"]
        row = self.main.db_query_one("SELECT amount, referral_paid_uah, status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(float(row[1] or 0), 15)
        self.assertEqual(str(row[2]), "pending")
        status, orders = self._user(f"/api/all-orders?user_id={REF_USER}", REF_USER)
        self.assertEqual(status, 200, orders)
        match = next(item for item in orders.get("orders") or [] if item["id"] == order_id)
        self.assertEqual(float(match.get("referral_paid_uah") or 0), 15)
        status, admin_orders = self._admin("/api/admin/orders")
        self.assertEqual(status, 200, admin_orders)
        admin_match = next(item for item in admin_orders.get("orders") or [] if item["id"] == order_id)
        self.assertEqual(float(admin_match.get("referral_paid_uah") or 0), 15)

        self.assertTrue(self.main.cancel_order_and_refund(order_id))
        self.assertEqual(self.growth.get_referral_balance(REF_USER)["balance_uah"], 15)
        self.main.cancel_order_and_refund(order_id)
        self.assertEqual(self.growth.get_referral_balance(REF_USER)["balance_uah"], 15)

        self._set_balance(REF_USER, 80)
        status, full = self._submit_uc(REF_USER, {"use_referral_balance": True})
        self.assertEqual(status, 200, full)
        self.assertTrue(full.get("fully_covered_by_referral"), full)
        self.assertEqual(float(full.get("final_price") or 0), 0)
        leftover = self.growth.get_referral_balance(REF_USER)["balance_uah"]
        self.assertEqual(leftover, 80 - float(self.main.get_effective_price(UC_PACK)))
        self.main.cancel_order_and_refund(full["order_id"])
        self.assertEqual(self.growth.get_referral_balance(REF_USER)["balance_uah"], 80)

    def test_referral_balance_cannot_be_double_spent(self):
        self._set_balance(RACE_USER, 40)
        results = []

        def worker():
            results.append(self._submit_uc(RACE_USER, {"use_referral_balance": True, "referral_uah": 40}))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        oks = [payload for status, payload in results if status == 200 and payload.get("ok")]
        fails = [payload for status, payload in results if not (status == 200 and payload.get("ok"))]
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(len(fails), 1, results)
        self.assertEqual(self.growth.get_referral_balance(RACE_USER)["balance_uah"], 0)
        hold = self.main.db_query_one(
            "SELECT COUNT(*) FROM referral_order_holds WHERE user_id=? AND status='held'",
            (RACE_USER,),
        )
        self.assertEqual(int(hold[0] or 0), 1)

    def test_vip_renewal_reminder_is_deduped_per_expiry_cycle(self):
        expires = (datetime.now() + timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (VIP_USER, 1, expires, self.main.created_at_now(), "test", "VIPREM1"),
        )
        first = self.plus.send_vip_renewal_reminders()
        second = self.plus.send_vip_renewal_reminders()
        self.assertGreaterEqual(first.get("sent", 0), 1)
        self.assertEqual(second.get("sent", 0), 0)
        row = self.main.db_query_one(
            "SELECT user_id FROM vip_renewal_reminders WHERE user_id=? AND expires_at=?",
            (VIP_USER, expires),
        )
        self.assertTrue(row)
        texts = [item["text"] for item in self.sent if item["chat_id"] == VIP_USER]
        self.assertTrue(any("VIP" in text and "Продовж" in text for text in texts), texts)

        scan_now = datetime.now() + timedelta(days=30)
        later = (scan_now + timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec("UPDATE user_vip SET expires_at=? WHERE user_id=?", (later, VIP_USER))
        third = self.plus.send_vip_renewal_reminders(now=scan_now)
        self.assertGreaterEqual(third.get("sent", 0), 1)

    def test_premium_3_6_12_reminders_are_deduped_per_order(self):
        now = datetime.now()
        cases = (
            ("PREM3", PREM_3, 90),
            ("PREM6", PREM_6, 180),
            ("PREM12", PREM_12, 365),
        )
        for order_id, pack, term in cases:
            done_at = (now - timedelta(days=term - 2.5)).strftime("%Y-%m-%d %H:%M:%S")
            self.main.db_exec("DELETE FROM orders WHERE id=?", (order_id,))
            self.main.db_exec("DELETE FROM premium_renewal_reminders WHERE order_id=?", (order_id,))
            self.main.db_exec(
                "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (order_id, "premuser", pack, "done", PREM_USER, "@buyer", done_at, "530", done_at),
            )
        first = self.plus.send_premium_renewal_reminders(now=now)
        second = self.plus.send_premium_renewal_reminders(now=now)
        self.assertGreaterEqual(first.get("sent", 0), 3)
        self.assertEqual(second.get("sent", 0), 0)
        for order_id, _pack, _term in cases:
            row = self.main.db_query_one("SELECT months FROM premium_renewal_reminders WHERE order_id=?", (order_id,))
            self.assertTrue(row, order_id)
        texts = [item["text"] for item in self.sent if item["chat_id"] == PREM_USER]
        self.assertTrue(any("Premium" in text for text in texts), texts)

    def test_dormant_winback_is_deduped_and_skips_banned(self):
        old = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        recent = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec("DELETE FROM orders WHERE chat_id IN (?,?)", (DORMANT_USER, ACTIVE_USER))
        self.main.db_exec("DELETE FROM dormant_winback_reminders WHERE user_id IN (?,?)", (DORMANT_USER, ACTIVE_USER))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("DORM1", "dorm", UC_PACK, "done", DORMANT_USER, "51230021", old, "40", old),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ACT1", "act", UC_PACK, "done", ACTIVE_USER, "51230022", recent, "40", recent),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
            (BANNED_USER, "test", self.main.created_at_now()),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("BAN1", "ban", UC_PACK, "done", BANNED_USER, "51230023", old, "40", old),
        )
        first = self.growth.send_dormant_winback_reminders()
        second = self.growth.send_dormant_winback_reminders()
        self.assertGreaterEqual(first.get("sent", 0), 1)
        self.assertEqual(second.get("sent", 0), 0)
        sent_ids = {item["chat_id"] for item in self.sent}
        self.assertIn(DORMANT_USER, sent_ids)
        self.assertNotIn(ACTIVE_USER, sent_ids)
        self.assertNotIn(BANNED_USER, sent_ids)
        markup = next(item["markup"] for item in self.sent if item["chat_id"] == DORMANT_USER)
        labels = [btn.get("text") for row in (markup or {}).get("inline_keyboard") or [] for btn in row]
        self.assertTrue(any("Повторити останнє замовлення" in (label or "") for label in labels), labels)

    def test_happy_hour_announces_channel_and_survives_channel_errors(self):
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (ALERT_USER,))
        self.main.db_exec(
            "INSERT INTO price_alerts (user_id, alert_type, pack_key, baseline_price, active, created_at) VALUES (?,?,?,?,?,?)",
            (ALERT_USER, "price_drop", UC_PACK, 40, 1, self.main.created_at_now()),
        )
        status, payload = self._admin("/api/admin/happy-hour", method="POST", body={"pct": 5, "hours": 2})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertTrue(payload["happy_hour"]["active"])
        channel_posts = [call for call in self.api_calls if call["method"] == "sendMessage"]
        self.assertTrue(channel_posts, self.api_calls)
        self.assertTrue(any(item["chat_id"] == ALERT_USER for item in self.sent), self.sent)
        markup = json.loads(channel_posts[0]["payload"].get("reply_markup") or "{}")
        url = markup["inline_keyboard"][0][0]["url"]
        self.assertTrue(url.startswith("https://t.me/"), url)
        self.assertIn("startapp=", url)
        self.assertNotIn("example.test", url)
        self.assertNotIn("60 UC", url)

        self.plus.stop_happy_hour()
        type(self).channel_fail = True
        status, payload = self._admin("/api/admin/happy-hour", method="POST", body={"pct": 4, "hours": 1})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertTrue(payload["happy_hour"]["active"])
        self.plus.stop_happy_hour()

    def test_startapp_deep_link_mapping_and_miniapp_js(self):
        mapping = {
            "pack_uc_60": UC_PACK,
            "pack_prime_1": PRIME_PACK,
            "pack_rp": "👑 Royal Pass (RP) - 220 грн",
            "pack_vip_1": "VIP Сквад (30 днів) - 99 грн",
            "pack_prem_3m": PREM_3,
        }
        for slug, pack in mapping.items():
            resolved = self.plus.resolve_startapp_param(slug)
            self.assertTrue(resolved.get("ok"), resolved)
            self.assertEqual(resolved.get("pack"), pack)
            status, payload = _http_json(f"{self.base}/api/resolve-startapp?startapp={slug}")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload.get("pack"), pack)
        cat = self.plus.resolve_startapp_param("pack_premium")
        self.assertEqual(cat.get("kind"), "tg")
        self.assertEqual(self.plus.startapp_slug_for_pack(UC_PACK), "pack_uc_60")
        web = self.plus.miniapp_webapp_url("pack_uc_60")
        self.assertTrue(web.startswith("https://example.test/app"), web)
        self.assertIn("startapp=pack_uc_60", web)
        channel = self.plus.telegram_startapp_link("pack_uc_60")
        self.assertTrue(channel.startswith("https://t.me/"), channel)
        self.assertIn("startapp=pack_uc_60", channel)
        self.assertNotIn("example.test", channel)
        root = self.plus.telegram_startapp_link("")
        self.assertTrue(root.startswith("https://t.me/"), root)
        self.assertIn("startapp=", root)
        self.assertTrue(root.endswith("startapp=shop") or "?startapp" in root)
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("initDataUnsafe?.start_param", html)
        self.assertIn("startapp", html)
        self.assertIn("resolveStartAppLocal", html)
        self.assertIn("Сплатити реферальним балансом", html)
        self.assertIn("Сегмент аудиторії", html)
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
        extracted = ROOT / "tests" / "_miniapp_retention_extract.js"
        try:
            extracted.write_text("\n".join(scripts), encoding="utf-8")
            result = subprocess.run(["node", "--check", str(extracted)], check=False, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        finally:
            if extracted.exists():
                extracted.unlink()

    def test_segmented_broadcast_audience_and_count_preview(self):
        old = (datetime.now() - timedelta(days=21)).strftime("%Y-%m-%d %H:%M:%S")
        now = self.main.created_at_now()
        for uid in (PRIME_USER, DORMANT_USER, CART_USER, ALERT_USER, UTM_USER, BUYER):
            self.main.update_user_profile(uid, username=f"u{uid}")
        self.main.db_exec("DELETE FROM orders WHERE id IN ('SEGPRIME','SEGDORM')")
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEGPRIME", "prime", PRIME_PACK, "done", PRIME_USER, "51230031", now, "45", now),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEGDORM", "dorm", UC_PACK, "done", DORMANT_USER, "51230032", old, "40", old),
        )
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (CART_USER,))
        self.main.db_exec("INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)", (CART_USER, UC_PACK, now))
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (ALERT_USER,))
        self.main.db_exec(
            "INSERT INTO price_alerts (user_id, alert_type, pack_key, baseline_price, active, created_at) VALUES (?,?,?,?,?,?)",
            (ALERT_USER, "new_rp", "rp", 0, 1, now),
        )
        self.plus.record_acquisition_source(UTM_USER, "src_tiktok1", is_new_user=True)

        status, all_aud = self._admin("/api/admin/push/audience")
        self.assertEqual(status, 200, all_aud)
        self.assertEqual(all_aud.get("count"), len(self.growth.collect_audience_ids()))
        self.assertTrue(all_aud.get("segments"))

        status, prime = self._admin("/api/admin/push/audience?segment=prime_premium")
        self.assertIn(PRIME_USER, self.growth.collect_audience_ids("prime_premium"))
        self.assertEqual(prime.get("count"), len(self.growth.collect_audience_ids("prime_premium")))

        status, dormant = self._admin("/api/admin/push/audience?segment=dormant")
        self.assertIn(DORMANT_USER, self.growth.collect_audience_ids("dormant"))
        self.assertEqual(dormant.get("count"), len(self.growth.collect_audience_ids("dormant")))

        status, cart = self._admin("/api/admin/push/audience?segment=cart")
        self.assertIn(CART_USER, self.growth.collect_audience_ids("cart"))
        self.assertEqual(cart.get("count"), len(self.growth.collect_audience_ids("cart")))

        status, alerts = self._admin("/api/admin/push/audience?segment=price_alerts")
        self.assertIn(ALERT_USER, self.growth.collect_audience_ids("price_alerts"))
        self.assertEqual(alerts.get("count"), len(self.growth.collect_audience_ids("price_alerts")))

        status, utm = self._admin("/api/admin/push/audience?segment=utm&utm=tiktok1")
        self.assertIn(UTM_USER, self.growth.collect_audience_ids("utm", "tiktok1"))
        self.assertEqual(utm.get("count"), len(self.growth.collect_audience_ids("utm", "tiktok1")))

        self.sent.clear()
        status, sent = self._admin(
            "/api/admin/push/send",
            method="POST",
            body={
                "message": "Сегмент кошика",
                "confirm": True,
                "wait": True,
                "segment": "cart",
                "attach_shop_button": False,
            },
        )
        self.assertEqual(status, 200, sent)
        sent_ids = {item["chat_id"] for item in self.sent}
        self.assertIn(CART_USER, sent_ids)
        self.assertNotIn(PRIME_USER, sent_ids)

    def test_postgres_adaptation_for_new_tables(self):
        sql = "INSERT OR IGNORE INTO vip_renewal_reminders (user_id, expires_at, sent_at) VALUES (?,?,?)"
        self.assertIn("ON CONFLICT", _adapt_sql(sql))
        sql2 = "INSERT OR IGNORE INTO premium_renewal_reminders (order_id, user_id, months, sent_at) VALUES (?,?,?,?)"
        self.assertIn("ON CONFLICT", _adapt_sql(sql2))
        sql3 = "INSERT OR REPLACE INTO dormant_winback_reminders (user_id, last_sent_at, last_order_id) VALUES (?,?,?)"
        self.assertIn("ON CONFLICT", _adapt_sql(sql3))
        pay = (ROOT / "payment_service.py").read_text(encoding="utf-8")
        self.assertNotIn("referral_order_holds", pay)
        self.assertNotIn("happy_hour", pay)

    def test_admin_channel_composer_auth_text_and_deeplink_buttons(self):
        status, payload = _http_json(
            f"{self.base}/api/admin/channel-post",
            method="POST",
            body={"kind": "custom", "text": "Привіт канал"},
        )
        self.assertIn(status, (401, 403), payload)
        self.assertFalse(payload.get("ok"))

        status, empty = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={"kind": "custom", "text": "   "},
        )
        self.assertEqual(status, 400, empty)
        self.assertIn("порожн", empty.get("error", ""))

        self.api_calls.clear()
        status, text_only = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={"kind": "custom", "text": "Звичайний пост без кнопки", "button_mode": "none"},
        )
        self.assertEqual(status, 200, text_only)
        self.assertTrue(text_only.get("ok"), text_only)
        send = next(call for call in self.api_calls if call["method"] == "sendMessage")
        self.assertEqual(send["payload"].get("text"), "Звичайний пост без кнопки")
        self.assertFalse(send["payload"].get("reply_markup"))

        self.api_calls.clear()
        status, root = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": "Відкрий магазин",
                "button_mode": "miniapp",
                "button_text": "🌸 Відкрити магазин",
            },
        )
        self.assertEqual(status, 200, root)
        markup = json.loads(next(call for call in self.api_calls if call["method"] == "sendMessage")["payload"]["reply_markup"])
        url = markup["inline_keyboard"][0][0]["url"]
        self.assertTrue(url.startswith("https://t.me/"), url)
        self.assertIn("startapp=", url)
        self.assertNotIn("example.test", url)

        self.api_calls.clear()
        status, shop = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": "UC вже в магазині",
                "button_mode": "shop",
                "target": "pack_uc",
                "button_text": "Купити UC",
            },
        )
        self.assertEqual(status, 200, shop)
        self.assertEqual(shop.get("start_param"), "pack_uc")
        markup = json.loads(next(call for call in self.api_calls if call["method"] == "sendMessage")["payload"]["reply_markup"])
        url = markup["inline_keyboard"][0][0]["url"]
        self.assertIn("startapp=pack_uc", url)
        resolved = self.plus.resolve_startapp_param("pack_uc")
        self.assertEqual(resolved.get("kind"), "category")
        self.assertEqual(resolved.get("cat"), "uc")

        self.api_calls.clear()
        status, svc = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": "Крути колесо",
                "button_mode": "service",
                "target": "svc_wheel",
            },
        )
        self.assertEqual(status, 200, svc)
        self.assertEqual(svc.get("start_param"), "svc_wheel")
        markup = json.loads(next(call for call in self.api_calls if call["method"] == "sendMessage")["payload"]["reply_markup"])
        url = markup["inline_keyboard"][0][0]["url"]
        self.assertIn("startapp=svc_wheel", url)
        resolved = self.plus.resolve_startapp_param("svc_wheel")
        self.assertEqual(resolved.get("kind"), "service")
        self.assertEqual(resolved.get("svc"), "wheel")
        checkin = self.plus.resolve_startapp_param("svc_checkin")
        self.assertEqual(checkin.get("kind"), "profile")

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Пост у канал магазину", html)
        self.assertIn("publishChannelComposerPost", html)
        self.assertIn("svc_wheel", html)
        self.assertIn("Без кнопки", html)
        self.assertIn("Конкретна категорія Магазину", html)
        self.assertIn("Конкретний розділ Сервісів", html)

    def test_audit_deeplinks_reminders_and_referral_reject(self):
        markup = self.plus.channel_buy_markup(pack=UC_PACK)
        url = markup["inline_keyboard"][0][0]["url"]
        self.assertTrue(url.startswith("https://t.me/"), url)
        self.assertIn("startapp=pack_uc_60", url)
        dm = self.plus.dm_miniapp_button("Відкрити", "pack_vip")
        self.assertIn("web_app", dm)
        self.assertTrue(dm["web_app"]["url"].startswith("https://example.test/app"), dm)
        self.assertNotIn("t.me", dm["web_app"]["url"])

        self._set_balance(REF_USER, 0)
        status, payload = self._submit_uc(REF_USER, {"use_referral_balance": True, "referral_uah": 10})
        self.assertEqual(status, 409, payload)
        self.assertFalse(payload.get("ok"))
        self.assertIn("Реферальний", payload.get("error", ""))

        self.assertIsNone(self.plus._parse_float("nan"))
        self.assertIsNone(self.growth._parse_float("inf"))
        self.assertEqual(self.plus._parse_float("12.5"), 12.5)

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("_payBasePayable", html)
        self.assertIn("setPayBasePayable", html)
        self.assertIn("_startAppApplying", html)
        self.assertIn("selectTgPremPack(mapped.pack_id)", html)
        self.assertIn("1024", html)

    def test_audit_caption_photo_and_banned_reminders(self):
        long_caption = "А" * 1025
        status, payload = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": long_caption,
                "photo_url": "https://example.test/photo.jpg",
                "button_mode": "none",
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("1024", payload.get("error", ""))

        status, bad_photo = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": "фото",
                "photo_b64": "bm90LWFuLWltYWdl",
                "button_mode": "none",
            },
        )
        self.assertEqual(status, 400, bad_photo)

        jpeg = (
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            + b"\x00" * 64
            + b"\xff\xd9"
        )
        import base64
        self.api_calls.clear()
        status, ok_photo = self._admin(
            "/api/admin/channel-post",
            method="POST",
            body={
                "kind": "custom",
                "text": "Пост з фото",
                "photo_b64": base64.b64encode(jpeg).decode("ascii"),
                "button_mode": "none",
            },
        )
        self.assertEqual(status, 200, ok_photo)
        self.assertTrue(any(call["method"] == "sendPhoto" for call in self.api_calls), self.api_calls)

        expires = (datetime.now() + timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        banned_vip = 882099
        self.main.db_exec(
            "INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
            (banned_vip, "test", self.main.created_at_now()),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (banned_vip, 1, expires, self.main.created_at_now(), "test", "VIPBAN"),
        )
        self.sent.clear()
        self.plus.send_vip_renewal_reminders()
        self.assertFalse(any(item["chat_id"] == banned_vip for item in self.sent), self.sent)
        row = self.main.db_query_one(
            "SELECT user_id FROM vip_renewal_reminders WHERE user_id=?",
            (banned_vip,),
        )
        self.assertFalse(row)

        fail_user = 882098
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (fail_user, 2, expires, self.main.created_at_now(), "test", "VIPFAIL"),
        )
        original = self.plus._ctx.get("telegram_sender")

        def failing_sender(chat_id, text, markup):
            if chat_id == fail_user:
                return False, "failed", "timeout"
            return original(chat_id, text, markup)

        self.plus.configure(telegram_sender=failing_sender)
        try:
            self.plus.send_vip_renewal_reminders()
            missed = self.main.db_query_one(
                "SELECT user_id FROM vip_renewal_reminders WHERE user_id=?",
                (fail_user,),
            )
            self.assertFalse(missed)
        finally:
            self.plus.configure(telegram_sender=original)

        none_user = 882097
        none_expires = (datetime.now() + timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (none_user, 1, none_expires, self.main.created_at_now(), "test", "VIPNONE"),
        )

        def none_sender(chat_id, text, markup):
            if chat_id == none_user:
                return None
            return original(chat_id, text, markup)

        self.plus.configure(telegram_sender=none_sender)
        try:
            self.plus.send_vip_renewal_reminders()
            missed_none = self.main.db_query_one(
                "SELECT user_id FROM vip_renewal_reminders WHERE user_id=?",
                (none_user,),
            )
            self.assertFalse(missed_none)
            self.assertFalse(self.plus._send_markup(none_user, "x", None))
        finally:
            self.plus.configure(telegram_sender=original)

        src = Path(self.main.__file__).read_text(encoding="utf-8")
        send_fn = src.split("def _send_tg_message(")[1].split("def _send_tg_message_async")[0]
        self.assertIn("return bool(parsed.get(\"ok\"))", send_fn)
        self.assertIn("return False", send_fn)

        src = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn("MAX_CHANNEL_POST_BYTES", src)
        self.assertIn("refund_referral_for_order(order_id)", src.split('if path == "/api/submit-tg-order":')[1][:4000])


if __name__ == "__main__":
    unittest.main()
