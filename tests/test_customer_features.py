#!/usr/bin/env python3
"""Customer features: New Year mode window, order progress tracker, FAQ."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
USER_A = 515151
USER_B = 626262


def _init_data(user_id):
    user = json.dumps({"id": user_id, "first_name": "T", "username": f"u{user_id}"}, separators=(",", ":"))
    return build_telegram_init_data({"auth_date": str(int(time.time())), "query_id": "AAEcf", "user": user}, BOT_TOKEN)


def cls_req(url, body):
    r = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(r, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode())


class _Base(unittest.TestCase):
    server = None
    thread = None
    base = None

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
        os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password")
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("OWNER_ID", "1440236609")
        os.environ.setdefault("DATA_DIR", "/tmp/customer-features-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import customer_features

        cls.main = main_mod
        cls.cf = customer_features
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        _, payload = cls_req(cls.base + "/api/admin/auth", {"password": os.environ["ADMIN_PASSWORD"]})
        cls.admin_token = payload.get("token") or ""

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def req(self, path, method="GET", body=None, user=None, admin=False):
        headers = {"Content-Type": "application/json"}
        if user:
            headers["X-Telegram-Init-Data"] = _init_data(user)
        if admin:
            headers["X-Admin-Token"] = self.admin_token
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw}


class NewYearWindowTests(_Base):
    def setUp(self):
        for k in ("newyear_mode", "newyear_promo_code", "newyear_start", "newyear_end"):
            self.main.set_setting(k, "")
        self.main.set_setting("newyear_mode", "auto")

    def kyiv(self, y, m, d, hh=12):
        # Kyiv is UTC+2 in winter; noon UTC is safely the same calendar day.
        return datetime(y, m, d, hh, 0, tzinfo=timezone.utc)

    def test_default_window_bounds(self):
        cf = self.cf
        self.assertFalse(cf.in_newyear_window(datetime(2026, 12, 19)))
        self.assertTrue(cf.in_newyear_window(datetime(2026, 12, 20)))
        self.assertTrue(cf.in_newyear_window(datetime(2026, 12, 31)))
        self.assertTrue(cf.in_newyear_window(datetime(2027, 1, 1)))
        self.assertTrue(cf.in_newyear_window(datetime(2027, 1, 14)))
        self.assertFalse(cf.in_newyear_window(datetime(2027, 1, 15)))
        self.assertFalse(cf.in_newyear_window(datetime(2027, 6, 1)))

    def test_auto_uses_kyiv_date(self):
        # 2026-12-19 22:30 UTC == 2026-12-20 00:30 Kyiv -> on
        self.assertTrue(self.cf.newyear_active(datetime(2026, 12, 19, 22, 30, tzinfo=timezone.utc)))
        # 2027-01-14 22:30 UTC == 2027-01-15 00:30 Kyiv -> off
        self.assertFalse(self.cf.newyear_active(datetime(2027, 1, 14, 22, 30, tzinfo=timezone.utc)))
        self.assertTrue(self.cf.newyear_active(self.kyiv(2026, 12, 28)))
        self.assertFalse(self.cf.newyear_active(self.kyiv(2027, 3, 1)))

    def test_admin_modes_override_window(self):
        self.main.set_setting("newyear_mode", "off")
        self.assertFalse(self.cf.newyear_active(self.kyiv(2026, 12, 28)))
        self.main.set_setting("newyear_mode", "on")
        self.assertTrue(self.cf.newyear_active(self.kyiv(2027, 6, 1)))

    def test_custom_window_and_validation(self):
        res = self.cf.save_newyear_settings({"newyear_start": "12-25", "newyear_end": "12-31"})
        self.assertTrue(res["ok"])
        self.assertFalse(self.cf.newyear_active(self.kyiv(2026, 12, 24)))
        self.assertTrue(self.cf.newyear_active(self.kyiv(2026, 12, 26)))
        self.assertFalse(self.cf.newyear_active(self.kyiv(2027, 1, 2)))
        self.assertFalse(self.cf.save_newyear_settings({"newyear_start": "13-40"})["ok"])
        self.assertFalse(self.cf.save_newyear_settings({"newyear_mode": "maybe"})["ok"])

    def test_promo_must_exist_and_is_shown_only_when_active(self):
        self.main.db_exec("DELETE FROM promo_codes WHERE code=?", ("NYTEST",))
        self.assertFalse(self.cf.save_newyear_settings({"newyear_promo_code": "NYTEST"})["ok"])
        self.main.db_exec(
            "INSERT INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
            ("NYTEST", "points_50", 50, -1, -1, "2026-12-20 10:00:00"),
        )
        self.assertTrue(self.cf.save_newyear_settings({"newyear_promo_code": "nytest", "newyear_mode": "on"})["ok"])
        status, data = self.req("/api/newyear")
        self.assertEqual(status, 200)
        self.assertTrue(data["newyear"]["active"])
        self.assertEqual(data["newyear"]["promo_code"], "NYTEST")
        self.cf.save_newyear_settings({"newyear_mode": "off"})
        _, data = self.req("/api/newyear")
        self.assertFalse(data["newyear"]["active"])
        self.assertEqual(data["newyear"]["promo_code"], "")
        self.main.db_exec("UPDATE promo_codes SET uses_left=0 WHERE code=?", ("NYTEST",))
        self.cf.save_newyear_settings({"newyear_mode": "on"})
        self.assertEqual(self.cf.newyear_public_payload()["promo_code"], "")
        self.main.db_exec("DELETE FROM promo_codes WHERE code=?", ("NYTEST",))

    def test_admin_endpoint_requires_admin(self):
        status, _ = self.req("/api/admin/newyear")
        self.assertIn(status, (401, 403))
        status, _ = self.req("/api/admin/newyear", "POST", {"newyear_mode": "off"})
        self.assertIn(status, (401, 403))
        status, data = self.req("/api/admin/newyear", "POST", {"newyear_mode": "off"}, admin=True)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["newyear"]["mode"], "off")


class OrderProgressTests(_Base):
    def setUp(self):
        self.main.db_exec("DELETE FROM orders WHERE id LIKE 'CFTEST%'")
        try:
            self.main.db_exec("DELETE FROM fragment_deliveries WHERE order_id LIKE 'CFTEST%'")
        except Exception:
            pass

    def add(self, oid, user, status, verified=0, completed=None):
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at, payment_verified) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (oid, "t", "60 UC", status, user, "5123456789", "2026-12-28 10:00:00", "50", completed, verified),
        )

    def test_derivation_states(self):
        d = self.cf.derive_order_progress
        p = d({"status": "pending", "created_at": "2026-12-28 10:00:00", "payment_verified": 0})
        self.assertEqual(p["current"], "awaiting_payment")
        self.assertEqual([s["state"] for s in p["steps"]], ["done", "current", "todo", "todo"])
        self.assertEqual(p["steps"][0]["at"], "2026-12-28 10:00")

        p = d({"status": "pending", "created_at": "2026-12-28 10:00:00", "payment_verified": 1})
        self.assertEqual(p["current"], "delivering")

        p = d({"status": "processing", "created_at": "2026-12-28 10:00:00"})
        self.assertEqual(p["current"], "delivering")
        self.assertEqual(p["steps"][2]["state"], "current")

        p = d({"status": "pending", "created_at": "x"}, {"status": "processing", "created_at": "2026-12-28 10:05:00"})
        self.assertEqual(p["current"], "delivering")
        self.assertEqual(p["steps"][2]["at"], "2026-12-28 10:05")

        p = d({"status": "pending"}, {"status": "manual", "created_at": "2026-12-28 10:05:00"})
        self.assertEqual(p["note"], "manual")

        p = d({"status": "done", "created_at": "a", "completed_at": "2026-12-28 10:30:00"})
        self.assertEqual(p["current"], "delivered")
        self.assertTrue(all(s["state"] == "done" for s in p["steps"]))
        self.assertEqual(p["steps"][3]["at"], "2026-12-28 10:30")

        for st, final in (("canceled", "canceled"), ("failed", "failed"), ("refunded", "refunded")):
            p = d({"status": st, "created_at": "a"})
            self.assertEqual(p["final"], final)
            if final == "failed":
                self.assertEqual(p["steps"][2]["state"], "error")
            else:
                self.assertEqual(p["steps"][-1]["key"], final)
                self.assertEqual(p["steps"][-1]["state"], "final")

        p = d({"status": "pending", "payment_verified": 1}, None, {"status": "pending"})
        self.assertEqual(p["note"], "refund_pending")
        p = d({"status": "pending"}, None, {"status": "done", "resolved_at": "2026-12-28 11:00:00"})
        self.assertEqual(p["final"], "refunded")

    def test_users_only_see_their_own_orders(self):
        self.add("CFTESTA1", USER_A, "done", 1, "2026-12-28 10:20:00")
        self.add("CFTESTB1", USER_B, "pending")
        status, data = self.req(f"/api/all-orders?user_id={USER_A}", user=USER_A)
        self.assertEqual(status, 200, data)
        ids = [o["id"] for o in data["orders"]]
        self.assertIn("CFTESTA1", ids)
        self.assertNotIn("CFTESTB1", ids)
        mine = next(o for o in data["orders"] if o["id"] == "CFTESTA1")
        self.assertEqual(mine["progress"]["current"], "delivered")

        # B tries to claim A's user_id
        status, data = self.req(f"/api/all-orders?user_id={USER_A}", user=USER_B)
        self.assertIn(status, (401, 403))
        status, data = self.req(f"/api/orders?user_id={USER_A}", user=USER_B)
        self.assertIn(status, (401, 403))
        # no auth at all
        status, _ = self.req(f"/api/all-orders?user_id={USER_A}")
        self.assertIn(status, (401, 403))
        status, data = self.req(f"/api/all-orders?user_id={USER_B}", user=USER_B)
        self.assertEqual(status, 200)
        ids = [o["id"] for o in data["orders"]]
        self.assertIn("CFTESTB1", ids)
        self.assertNotIn("CFTESTA1", ids)


class FaqTests(_Base):
    def test_faq_endpoint_languages(self):
        for lang in ("uk", "ru", "en"):
            status, data = self.req(f"/api/faq?lang={lang}")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(data["items"]), 5)
            self.assertTrue(data["manager_url"].startswith("https://t.me/"))
        _, uk = self.req("/api/faq?lang=uk")
        text = " ".join(i["q"] + i["a"] for i in uk["items"])
        self.assertIn("Memo", text)
        self.assertIn("Monobank", text)
        _, xx = self.req("/api/faq?lang=xx")
        self.assertEqual(xx["items"], uk["items"])

    def test_faq_command_registered_and_text(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('CommandHandler("faq", faq_command)', src)
        self.assertTrue(callable(self.main.faq_command))
        text = self.cf.faq_text("uk")
        self.assertIn("Часті питання", text)
        self.assertIn("коментар", text)


class SecurityReviewTests(_Base):
    def setUp(self):
        self.cf.invalidate_newyear_cache()

    def test_admin_newyear_rejects_non_admins_and_forged_tokens(self):
        for headers_user in (None, USER_A):
            status, _ = self.req("/api/admin/newyear", user=headers_user)
            self.assertEqual(status, 403)
            status, _ = self.req("/api/admin/newyear", "POST", {"newyear_mode": "off"}, user=headers_user)
            self.assertEqual(status, 403)
        import urllib.request
        r = urllib.request.Request(self.base + "/api/admin/newyear", headers={"X-Admin-Token": _init_data(USER_A)})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status = e.code
        self.assertEqual(status, 403)
        self.assertNotEqual(self.cf.newyear_settings()["mode"], "off")

    def test_settings_input_validation(self):
        cf = self.cf
        for bad in ({"newyear_mode": ["on"]}, {"newyear_mode": {"x": 1}}, {"newyear_mode": True},
                    {"newyear_promo_code": "<img src=x onerror=alert(1)>"}, {"newyear_promo_code": ["A"]},
                    {"newyear_promo_code": "A" * 40}, {"newyear_promo_code": "<script>x</script>"},
                    {"newyear_start": "02-30"}, {"newyear_start": "04-31"}, {"newyear_end": "1-1"},
                    {"newyear_start": ["12-20"]}, {"newyear_end": "12-20-2026"}):
            self.assertFalse(cf.save_newyear_settings(bad)["ok"], bad)
        self.assertFalse(cf.save_newyear_settings(["on"])["ok"])
        self.assertTrue(cf.save_newyear_settings({"newyear_start": "02-29"})["ok"])
        cf.save_newyear_settings({"newyear_start": "12-20"})

    def test_secret_promo_is_not_exposed_on_banner(self):
        self.main.db_exec("DELETE FROM promo_codes WHERE code=?", ("HIDDENNY",))
        self.main.db_exec(
            "INSERT INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at, secret) VALUES (?,?,?,?,?,?,?)",
            ("HIDDENNY", "points_50", 50, -1, -1, "2026-12-20 10:00:00", 1),
        )
        self.cf.save_newyear_settings({"newyear_promo_code": "HIDDENNY", "newyear_mode": "on"})
        _, data = self.req("/api/newyear")
        self.assertEqual(data["newyear"]["promo_code"], "")
        self.main.db_exec("DELETE FROM promo_codes WHERE code=?", ("HIDDENNY",))
        self.cf.save_newyear_settings({"newyear_promo_code": "", "newyear_mode": "auto"})

    def test_idor_progress_never_leaks_other_users_orders(self):
        m = self.main
        m.db_exec("DELETE FROM orders WHERE id LIKE 'CFSEC%'")
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("CFSECA", "a", "60 UC", "done", USER_A, "5123456789", "2026-12-28 10:00:00", "50"),
        )
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("CFSECB", "b", "60 UC", "pending", USER_B, "5123456789", "2026-12-28 10:00:00", "50"),
        )
        for path in ("/api/all-orders", "/api/orders"):
            for q in (f"?user_id={USER_A}", f"?user_id={USER_A}&order_id=CFSECA", "?id=CFSECA", ""):
                status, data = self.req(path + q, user=USER_B)
                if status == 200:
                    ids = [o["id"] for o in data.get("orders", [])]
                    self.assertNotIn("CFSECA", ids, (path, q))
                    self.assertIn("CFSECB", ids)
                else:
                    self.assertIn(status, (401, 403))
            status, _ = self.req(path + f"?user_id={USER_B}")
            self.assertIn(status, (401, 403))
        import urllib.request
        r = urllib.request.Request(self.base + f"/api/all-orders?user_id={USER_A}", headers={"X-Telegram-Init-Data": _init_data(USER_A) + "x"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status = e.code
        self.assertIn(status, (401, 403))
        m.db_exec("DELETE FROM orders WHERE id LIKE 'CFSEC%'")

    def test_miniapp_escapes_dynamic_text(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("codeEl.textContent = _nyState.promo;", html)
        self.assertNotIn("nyPromoCode').innerHTML", html)
        self.assertIn("${esc(it.q)}", html)
        self.assertIn("${esc(it.a)}", html)
        self.assertIn("${esc(st.at || '')}", html)
        self.assertIn("st.textContent = (ny.active", html)

    def test_public_endpoints_are_rate_limited_and_leak_nothing(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('if not _rl_allow(f"ip-get:{ip}", 200, 60):', src)
        for path in ("/api/newyear", "/api/faq"):
            status, data = self.req(path)
            self.assertEqual(status, 200)
            blob = json.dumps(data).lower()
            for word in ("token", "seed", "password", "secret"):
                self.assertNotIn(word, blob)


if __name__ == "__main__":
    unittest.main()
