#!/usr/bin/env python3
"""Fragment automatic Stars / Premium delivery (mocked providers, no network)."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
USER_ID = 884301
DATA_DIR = "/tmp/nezuko-fragment-delivery-tests"
WORDS = " ".join(f"word{i}" for i in range(1, 25))
STARS_PACK = "⭐ 100 Зірок Telegram"

ENV_KEYS = (
    "FRAGMENT_PROVIDER", "FRAGMENT_WALLET_SEED", "FRAGMENT_API_KEY",
    "FRAGMENT_AUTO_DELIVERY_ENABLED", "FRAGMENT_MAX_ORDER_STARS", "FRAGMENT_MAX_ORDER_TON",
)

PRICES = {
    "success": True,
    "stars": {"price_with_commission_no_kyc": "0.021142725"},
    "premium": {
        "3_months": {"price_with_commission_no_kyc": "16.892125"},
        "6_months": {"price_with_commission_no_kyc": "22.5362"},
        "12_months": {"price_with_commission_no_kyc": "40.8619"},
    },
}


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except Exception:
            return exc.code, {"raw": raw}


class FakeFragment:
    """Records provider calls and returns scripted responses."""

    def __init__(self):
        self.calls = []
        self.stars_mode = "queued"      # queued | direct | error | http500 | network
        self.queue_final = "completed"
        self.premium_mode = "direct"

    def purchases(self):
        return [c for c in self.calls if c["method"] == "POST" and c["url"].endswith("/buy")]

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": body})
        if url.endswith("/api/v1/prices"):
            return 200, PRICES
        if "/api/v1/queue/" in url:
            return 200, {"success": True, "data": {"status": self.queue_final, "transaction_hash": "tx_q"}}
        if url.endswith("/api/v1/stars/buy"):
            if self.stars_mode == "network":
                raise TimeoutError("read timed out")
            if self.stars_mode == "http500":
                return 500, {"success": False, "error": {"error_code": "INTERNAL", "message": "boom"}}
            if self.stars_mode == "error":
                return 400, {"success": False, "error": {"error_code": "USER_NOT_FOUND", "message": "no user"}}
            if self.stars_mode == "direct":
                return 200, {"success": True, "data": {"status": "completed", "transaction_hash": "tx_s"}}
            return 200, {"success": True, "data": {"request_id": "req_123", "status": "queued"}}
        if url.endswith("/api/v1/premium/buy"):
            if self.premium_mode == "error":
                return 400, {"success": False, "error": {"error_code": "INSUFFICIENT_BALANCE", "message": "low"}}
            return 200, {"success": True, "data": {"transaction_hash": "tx_p"}}
        if "recipient/search" in url:
            return 200, {"recipient_hash": "rh_1"}
        if url.endswith("/orders/star") or url.endswith("/orders/premium"):
            return 202, {"order_id": "po_1", "status": "completed", "amount": 2.5}
        raise AssertionError(f"unexpected call {method} {url}")


class FragmentUnitTests(unittest.TestCase):
    def setUp(self):
        import fragment_delivery as fd
        self.fd = fd

    def test_seed_plain_words_are_base64_encoded(self):
        with patch.dict(os.environ, {"FRAGMENT_WALLET_SEED": "  " + WORDS.upper().replace(" ", "   ") + " "}):
            got = self.fd._wallet_seed_b64()
        self.assertEqual(base64.b64decode(got).decode(), WORDS)

    def test_seed_base64_passthrough_and_invalid(self):
        encoded = base64.b64encode(WORDS.encode()).decode()
        with patch.dict(os.environ, {"FRAGMENT_WALLET_SEED": encoded}):
            self.assertEqual(self.fd._wallet_seed_b64(), encoded)
        with patch.dict(os.environ, {"FRAGMENT_WALLET_SEED": "only three words"}):
            self.assertEqual(self.fd._wallet_seed_b64(), "")
        with patch.dict(os.environ, {"FRAGMENT_WALLET_SEED": ""}):
            self.assertEqual(self.fd._wallet_seed_b64(), "")

    def test_username_normalization(self):
        fd = self.fd
        self.assertEqual(fd.normalize_username("@Durov_test"), "Durov_test")
        self.assertEqual(fd.normalize_username("  @@durov "), "durov")
        self.assertEqual(fd.normalize_username("https://t.me/durov"), "durov")
        for bad in ("", None, "abc", "12345", "bad name", "кирилиця", "durov!"):
            self.assertIsNone(fd.normalize_username(bad), bad)

    def test_pack_classification(self):
        fd = self.fd
        self.assertEqual(fd.classify_pack(STARS_PACK), {"kind": "stars", "stars": 100})
        for m in (3, 6, 12):
            self.assertEqual(fd.classify_pack(f"Telegram Premium {m} міс"), {"kind": "premium", "months": m})
        self.assertEqual(fd.classify_pack("prem_6m"), {"kind": "premium", "months": 6})
        self.assertIsNone(fd.classify_pack("60 UC"))
        self.assertIsNone(fd.classify_pack("⭐ 50 Stars (бонус)"))

    def test_provider_default_and_selection(self):
        with patch.dict(os.environ, {"FRAGMENT_PROVIDER": ""}):
            self.assertEqual(self.fd.provider_name(), "fragment_space")
        with patch.dict(os.environ, {"FRAGMENT_PROVIDER": "Qonix"}):
            self.assertEqual(self.fd.provider_name(), "qonix")
        with patch.dict(os.environ, {"FRAGMENT_PROVIDER": "nonsense"}):
            self.assertEqual(self.fd.provider_name(), "fragment_space")

    def test_redact_hides_seed_and_key(self):
        with patch.dict(os.environ, {"FRAGMENT_WALLET_SEED": WORDS, "FRAGMENT_API_KEY": "secretkey123"}):
            out = self.fd.redact(f"bad {WORDS} key secretkey123 word7")
        self.assertNotIn(WORDS, out)
        self.assertNotIn("secretkey123", out)
        self.assertNotIn("word7", out)


class FragmentFlowTests(unittest.TestCase):
    server = None
    token = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = DATA_DIR
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import fragment_delivery as fd

        cls.main = main_mod
        cls.fd = fd
        cls.tg_calls = []

        def fake_tg(method, fields=None, files=None, timeout=8):
            cls.tg_calls.append({"method": method, "fields": dict(fields or {})})
            return True

        main_mod._tg_api_request = fake_tg
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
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
        shutil.rmtree(DATA_DIR, ignore_errors=True)

    def setUp(self):
        self._env = patch.dict(os.environ, {k: "" for k in ENV_KEYS})
        self._env.start()
        os.environ["FRAGMENT_WALLET_SEED"] = WORDS
        os.environ["FRAGMENT_AUTO_DELIVERY_ENABLED"] = "1"
        self.fake = FakeFragment()
        self.fd.set_http_impl(self.fake)
        self.fd.POLL_INTERVAL_SEC = 0
        self.main.db_exec("DELETE FROM fragment_deliveries")
        self.main.db_exec("DELETE FROM settings WHERE key=?", (self.fd.SETTING_ENABLED,))
        self.main.invalidate_settings_cache(self.fd.SETTING_ENABLED)
        self.main.db_exec("DELETE FROM settings WHERE key=?", (self.fd.SETTING_PAYMENT_METHOD,))
        self.main.invalidate_settings_cache(self.fd.SETTING_PAYMENT_METHOD)
        self.admin_msgs = []
        self.buyer_msgs = []
        self.fd.configure(
            notify_admin=lambda text: self.admin_msgs.append(text),
            notify_buyer=lambda chat_id, item: self.buyer_msgs.append((chat_id, dict(item))),
        )
        self.main.reset_rate_limits()
        type(self).tg_calls = []
        self.created = []

    def tearDown(self):
        for oid in self.created:
            self.main.db_exec("DELETE FROM orders WHERE id=?", (oid,))
            self.main.db_exec("DELETE FROM fragment_deliveries WHERE order_id=?", (oid,))
        self.fd.set_http_impl(None)
        self._env.stop()

    # helpers
    def _order(self, oid, pack=STARS_PACK, tag="@buyer_one", status="pending"):
        self.created.append(oid)
        self.main.db_exec("DELETE FROM orders WHERE id=?", (oid,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            (oid, "buyer", pack, status, USER_ID, tag, self.main.created_at_now(), "80"),
        )

    def _delivery(self, oid):
        return self.fd.get_delivery(oid)

    def _admin(self, path, method="GET", body=None, token=True):
        return _http_json(f"{self.base}{path}", method=method, body=body,
                          headers={"X-Admin-Token": self.token} if token else {})

    # tests
    def test_schema_table_exists(self):
        cols = [str(c).lower() for c in __import__("db_compat").get_table_columns(self.main.conn, "fragment_deliveries")]
        self.assertIn("order_id", cols)
        self.assertIn("status", cols)

    def test_stars_queued_delivery_sends_base64_seed(self):
        self._order("FDSTARS1")
        res = self.fd.deliver_order("FDSTARS1")
        self.assertTrue(res["ok"], res)
        buys = self.fake.purchases()
        self.assertEqual(len(buys), 1)
        self.assertTrue(buys[0]["url"].startswith("https://api.fragment-api.space/api/v1/stars/buy"))
        self.assertEqual(buys[0]["body"]["amount"], 100)
        self.assertEqual(buys[0]["body"]["username"], "@buyer_one")
        self.assertEqual(base64.b64decode(buys[0]["body"]["seed"]).decode(), WORDS)
        self.assertNotIn("fragment_cookies", buys[0]["body"])
        d = self._delivery("FDSTARS1")
        self.assertEqual(d["status"], "delivered")
        self.assertEqual(d["provider_ref"], "req_123")
        self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='FDSTARS1'")[0], "done")
        self.assertEqual(self.buyer_msgs, [(USER_ID, {"kind": "stars", "stars": 100})])

    def test_premium_3_6_12_months(self):
        for m in (3, 6, 12):
            oid = f"FDPREM{m}"
            self._order(oid, pack=f"Telegram Premium {m} міс", tag="premium_user")
            res = self.fd.deliver_order(oid)
            self.assertTrue(res["ok"], res)
            self.assertEqual(self._delivery(oid)["status"], "delivered")
        prem = [c for c in self.fake.purchases() if c["url"].endswith("/api/v1/premium/buy")]
        self.assertEqual([c["body"]["duration"] for c in prem], [3, 6, 12])
        self.assertTrue(all(c["body"]["username"] == "@premium_user" for c in prem))
        self.assertEqual([i["months"] for _, i in self.buyer_msgs], [3, 6, 12])

    def test_idempotent_no_double_send_on_retries(self):
        self._order("FDDUP1")
        self.assertTrue(self.fd.deliver_order("FDDUP1")["ok"])
        for _ in range(3):
            again = self.fd.deliver_order("FDDUP1")
            self.assertEqual(again["status"], "delivered")
        self.main.db_exec("UPDATE orders SET status='pending' WHERE id='FDDUP1'")
        self.fd.deliver_order("FDDUP1")
        retry = self.fd.deliver_order("FDDUP1", retry=True)
        self.assertFalse(retry["ok"])
        self.assertEqual(len(self.fake.purchases()), 1)

    def test_concurrent_hooks_send_once(self):
        self._order("FDRACE1")
        threads = [threading.Thread(target=self.fd.deliver_order, args=("FDRACE1",)) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.fake.purchases()), 1)

    def test_disabled_by_default_falls_back_to_manual(self):
        os.environ["FRAGMENT_AUTO_DELIVERY_ENABLED"] = ""
        self.assertFalse(self.fd.is_enabled())
        self._order("FDOFF1")
        res = self.fd.deliver_order("FDOFF1")
        self.assertEqual(res["status"], "manual")
        self.assertEqual(self.fake.purchases(), [])
        self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='FDOFF1'")[0], "pending")
        self.assertTrue(any("ручна видача" in m for m in self.admin_msgs))

    def test_unconfigured_falls_back(self):
        os.environ["FRAGMENT_WALLET_SEED"] = ""
        self._order("FDNOCFG")
        self.assertEqual(self.fd.deliver_order("FDNOCFG")["status"], "manual")
        self.assertEqual(self.fake.purchases(), [])

    def test_missing_or_invalid_username_falls_back(self):
        self._order("FDNOTAG", tag="bad tag!")
        self.assertEqual(self.fd.deliver_order("FDNOTAG")["status"], "manual")
        self.assertEqual(self.fake.purchases(), [])

    def test_stars_cap(self):
        os.environ["FRAGMENT_MAX_ORDER_STARS"] = "50"
        self._order("FDCAP1")
        res = self.fd.deliver_order("FDCAP1")
        self.assertEqual(res["status"], "manual")
        self.assertIn("ліміт", self._delivery("FDCAP1")["error"])
        self.assertEqual(self.fake.purchases(), [])

    def test_ton_cap(self):
        os.environ["FRAGMENT_MAX_ORDER_TON"] = "10"
        self._order("FDCAPTON", pack="Telegram Premium 3 міс")
        self.assertEqual(self.fd.deliver_order("FDCAPTON")["status"], "manual")
        self.assertEqual(self.fake.purchases(), [])
        os.environ["FRAGMENT_MAX_ORDER_TON"] = "20"
        self._order("FDCAPOK", pack="Telegram Premium 3 міс")
        self.assertTrue(self.fd.deliver_order("FDCAPOK")["ok"])

    def test_api_error_falls_back_and_retry_works(self):
        self.fake.stars_mode = "error"
        self._order("FDERR1")
        res = self.fd.deliver_order("FDERR1")
        self.assertEqual(res["status"], "failed")
        self.assertIn("USER_NOT_FOUND", self._delivery("FDERR1")["error"])
        self.assertTrue(any("ручна видача" in m for m in self.admin_msgs))
        self.fake.stars_mode = "queued"
        status, payload = self._admin("/api/admin/fragment-delivery/retry", "POST", {"order_id": "FDERR1"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self._delivery("FDERR1")["status"], "delivered")
        self.assertEqual(len(self.fake.purchases()), 2)

    def test_network_error_is_uncertain_and_never_retried(self):
        self.fake.stars_mode = "network"
        self._order("FDNET1")
        self.assertEqual(self.fd.deliver_order("FDNET1")["status"], "uncertain")
        self.fake.stars_mode = "queued"
        self.fd.deliver_order("FDNET1")
        retry = self.fd.deliver_order("FDNET1", retry=True)
        self.assertFalse(retry["ok"])
        status, payload = self._admin("/api/admin/fragment-delivery/retry", "POST", {"order_id": "FDNET1"})
        self.assertEqual(status, 400)
        self.assertEqual(len(self.fake.purchases()), 1)

    def test_server_error_is_uncertain(self):
        self.fake.stars_mode = "http500"
        self._order("FD500")
        self.assertEqual(self.fd.deliver_order("FD500")["status"], "uncertain")

    def test_queue_failure_falls_back(self):
        self.fake.queue_final = "failed"
        self._order("FDQFAIL")
        self.assertEqual(self.fd.deliver_order("FDQFAIL")["status"], "failed")

    def test_restart_marks_processing_uncertain(self):
        self._order("FDRESTART")
        self.main.db_exec(
            "INSERT INTO fragment_deliveries (order_id, kind, status, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("FDRESTART", "stars", "processing", "x", "x"),
        )
        self.assertEqual(self.fd.recover_interrupted(), 1)
        self.assertEqual(self._delivery("FDRESTART")["status"], "uncertain")
        self.fd.deliver_order("FDRESTART")
        self.assertEqual(self.fake.purchases(), [])

    def test_non_stars_orders_untouched(self):
        self._order("FDUC1", pack="60 UC", tag="51234567")
        self.assertFalse(self.fd.maybe_schedule_for_paid_order("FDUC1"))
        self.assertEqual(self.fd.deliver_order("FDUC1")["status"], "skipped")
        self.assertIsNone(self._delivery("FDUC1"))

    def test_canceled_order_not_delivered(self):
        self._order("FDCANC", status="canceled")
        self.assertEqual(self.fd.deliver_order("FDCANC")["status"], "skipped")
        self.assertEqual(self.fake.purchases(), [])

    def test_optional_partner_providers(self):
        for prov in ("fragmentapi", "qonix"):
            os.environ["FRAGMENT_PROVIDER"] = prov
            os.environ["FRAGMENT_API_KEY"] = "partner-key"
            oid = f"FDPART{prov}"
            self._order(oid)
            self.assertTrue(self.fd.deliver_order(oid)["ok"])
            self.assertEqual(self._delivery(oid)["provider"], prov)
        posts = [c for c in self.fake.calls if c["url"].endswith("/orders/star")]
        self.assertEqual(len(posts), 2)
        self.assertTrue(posts[0]["url"].startswith("https://v1.fragmentapi.app/"))
        self.assertTrue(posts[1]["url"].startswith("https://api.qonixcore.com/"))
        self.assertEqual(posts[0]["headers"]["API-Key"], "partner-key")
        self.assertEqual(posts[0]["headers"]["Idempotency-Key"], posts[0]["headers"]["Idempotency-Key"])

    def test_paid_order_hook_triggers_delivery_for_stars(self):
        self._order("FDHOOK1")
        done = threading.Event()
        orig = self.fd.deliver_order

        def wrapped(*a, **k):
            try:
                return orig(*a, **k)
            finally:
                done.set()

        with patch.object(self.fd, "deliver_order", side_effect=wrapped):
            self.assertTrue(self.fd.maybe_schedule_for_paid_order("FDHOOK1"))
            self.assertTrue(done.wait(10))
        self.assertEqual(self._delivery("FDHOOK1")["status"], "delivered")

    def test_paid_order_hook_never_raises(self):
        self._order("FDHOOK2")
        with patch.object(self.fd, "schedule_delivery", side_effect=RuntimeError("boom")):
            self.assertFalse(self.fd.maybe_schedule_for_paid_order("FDHOOK2"))
        with patch.dict(self.fd._ctx, {"db_query_one": None}):
            self.assertFalse(self.fd.maybe_schedule_for_paid_order("FDHOOK2"))

    def test_payment_paths_call_fragment_hook(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("fragment_delivery.maybe_schedule_for_paid_order("), 5)

    def test_admin_status_toggle_and_no_secret_leak(self):
        status, payload = self._admin("/api/admin/fragment-delivery", token=False)
        self.assertEqual(status, 403)
        status, payload = self._admin("/api/admin/fragment-delivery/toggle", "POST", {"enabled": False})
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["enabled"])
        self.assertFalse(self.fd.is_enabled())
        status, payload = self._admin("/api/admin/fragment-delivery/toggle", "POST", {"enabled": True})
        self.assertTrue(payload["enabled"])
        self._order("FDADM1")
        self.fd.deliver_order("FDADM1")
        status, payload = self._admin("/api/admin/fragment-delivery")
        self.assertEqual(status, 200)
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["provider"], "fragment_space")
        self.assertEqual(payload["recent"][0]["order_id"], "FDADM1")
        blob = json.dumps(payload)
        self.assertNotIn(WORDS, blob)
        self.assertNotIn(base64.b64encode(WORDS.encode()).decode(), blob)
        self.assertNotIn("word12", blob)

    def test_admin_retry_requires_admin_and_rejects_delivered(self):
        status, _ = self._admin("/api/admin/fragment-delivery/retry", "POST", {"order_id": "X"}, token=False)
        self.assertEqual(status, 403)
        self._order("FDADM2")
        self.fd.deliver_order("FDADM2")
        status, payload = self._admin("/api/admin/fragment-delivery/retry", "POST", {"order_id": "FDADM2"})
        self.assertEqual(status, 400)
        self.assertEqual(len(self.fake.purchases()), 1)

    def test_admin_test_send_stars_and_premium(self):
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "@my_self_test", "product_type": "stars", "amount": 50})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "delivered")
        buys = self.fake.purchases()
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["body"]["amount"], 50)
        self.assertEqual(buys[0]["body"]["username"], "@my_self_test")
        self.assertEqual(base64.b64decode(buys[0]["body"]["seed"]).decode(), WORDS)
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "premium", "amount": 6})
        self.assertEqual(status, 200, payload)
        prem = [c for c in self.fake.purchases() if c["url"].endswith("/api/v1/premium/buy")]
        self.assertEqual(prem[0]["body"]["duration"], 6)
        _, st = self._admin("/api/admin/fragment-delivery")
        tests = [d for d in st["recent"] if d["is_test"]]
        self.assertEqual(len(tests), 2)
        self.assertTrue(all(not d["can_retry"] for d in tests))
        blob = json.dumps(st) + json.dumps(payload)
        self.assertNotIn(WORDS, blob)
        self.assertNotIn("word5", blob)

    def test_admin_test_send_works_when_auto_delivery_off(self):
        os.environ["FRAGMENT_AUTO_DELIVERY_ENABLED"] = ""
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50})
        self.assertEqual(status, 200, payload)

    def test_admin_test_send_requires_admin_and_validates(self):
        status, _ = self._admin("/api/admin/fragment/test-send", "POST",
                                {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50}, token=False)
        self.assertEqual(status, 403)
        for body in (
            {"recipient_username": "bad name", "product_type": "stars", "amount": 50},
            {"recipient_username": "my_self_test", "product_type": "stars", "amount": 10},
            {"recipient_username": "my_self_test", "product_type": "premium", "amount": 5},
            {"recipient_username": "my_self_test", "product_type": "uc", "amount": 50},
            {"recipient_username": "my_self_test", "product_type": "stars", "amount": "abc"},
        ):
            status, payload = self._admin("/api/admin/fragment/test-send", "POST", body)
            self.assertEqual(status, 400, (body, payload))
            self.assertTrue(payload.get("error"))
        self.assertEqual(self.fake.purchases(), [])

    def test_admin_test_send_not_configured_cap_and_insufficient_balance(self):
        os.environ["FRAGMENT_WALLET_SEED"] = ""
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50})
        self.assertEqual(status, 400)
        self.assertEqual(payload["status"], "not_configured")
        self.assertIn("не налаштовано", payload["error"])
        os.environ["FRAGMENT_WALLET_SEED"] = WORDS
        os.environ["FRAGMENT_MAX_ORDER_STARS"] = "50"
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 100})
        self.assertEqual(payload["status"], "over_cap")
        os.environ["FRAGMENT_MAX_ORDER_STARS"] = ""
        self.assertEqual(self.fake.purchases(), [])

        def low_balance(method, url, headers, body, timeout):
            if url.endswith("/api/v1/stars/buy"):
                self.fake.calls.append({"method": method, "url": url, "headers": {}, "body": body})
                return 400, {"success": False, "error": {"error_code": "INSUFFICIENT_BALANCE", "message": "wallet " + WORDS}}
            return self.fake(method, url, headers, body, timeout)

        self.fd.set_http_impl(low_balance)
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50})
        self.assertEqual(status, 400)
        self.assertIn("Недостатньо TON", payload["error"])
        self.assertNotIn("word3", json.dumps(payload, ensure_ascii=False))

    def test_miniapp_has_fragment_delivery_admin_section(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Тестова відправка", html)
        self.assertIn("/api/admin/fragment/test-send", html)

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Автовидача Fragment (Stars / Premium)", html)
        self.assertIn("Повторити видачу Fragment", html)
        self.assertIn("/api/admin/fragment-delivery/retry", html)

    def test_buyer_notifications_localized(self):
        import i18n
        for lang in ("uk", "ru", "en"):
            self.assertIn("100", i18n.t(lang, "fragment_stars_delivered", stars=100))
            self.assertIn("6", i18n.t(lang, "fragment_premium_delivered", months=6))
        self.assertNotEqual(i18n.t("uk", "fragment_stars_delivered", stars=1), i18n.t("en", "fragment_stars_delivered", stars=1))


USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
USDT_MASTER_RAW = "0:B113A994B5024A16719F69139328EB759596C38A25F59028B146FECDC3621DFE"
WALLET = "UQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAJKZ"


class FragmentCurrencyTests(FragmentFlowTests):
    """USDT on TON / TON / auto currency selection (mocked provider and TON API)."""

    def setUp(self):
        super().setUp()
        self._addr_env = patch.dict(os.environ, {"FRAGMENT_WALLET_ADDRESS": "", "FRAGMENT_PAYMENT_METHOD": ""})
        self._addr_env.start()
        self.fd.reset_wallet_balance_cache()
        self.script = {}      # payment_method -> response behaviour
        self.balances = None  # (ton, usdt) or None

    def tearDown(self):
        self._addr_env.stop()
        super().tearDown()

    def _router(self, method, url, headers, body, timeout):
        if "tonapi.io" in url:
            self.fake.calls.append({"method": method, "url": url, "headers": {}, "body": body})
            if self.balances is None:
                return 500, {}
            ton, usdt = self.balances
            if url.endswith("/jettons"):
                return 200, {"balances": [{"balance": str(int(usdt * 1_000_000)),
                                           "jetton": {"address": USDT_MASTER, "decimals": 6, "symbol": "USD₮"}}]}
            return 200, {"balance": str(int(ton * 1_000_000_000))}
        if url.endswith("/buy"):
            pm = (body or {}).get("payment_method")
            behaviour = self.script.get(pm)
            if behaviour:
                self.fake.calls.append({"method": method, "url": url, "headers": {}, "body": body})
                if behaviour == "insufficient":
                    return 400, {"success": False, "error": {"error_code": "INSUFFICIENT_BALANCE", "message": "low USDT"}}
                if behaviour == "insufficient402":
                    return 402, {"success": False, "error": {"error_code": "INSUFFICIENT_WALLET_BALANCE", "message": "low"}}
                if behaviour == "unsupported":
                    return 422, {"success": False, "error": {"error_code": "VALIDATION_ERROR",
                                                             "message": "payment_method usdt_ton is not supported for Premium"}}
                if behaviour == "user_missing":
                    return 400, {"success": False, "error": {"error_code": "USER_NOT_FOUND", "message": "no user"}}
                if behaviour == "timeout":
                    raise TimeoutError("read timed out")
                if behaviour == "http500":
                    return 500, {"success": False, "error": {"error_code": "INTERNAL", "message": "boom"}}
                if behaviour == "queued_then_insufficient":
                    return 200, {"success": True, "data": {"request_id": "req_low", "status": "queued"}}
                if behaviour == "queued_then_usdt_insufficient":
                    return 200, {"success": True, "data": {"request_id": "req_usdt_low", "status": "queued"}}
                if behaviour == "queued_then_user_missing":
                    return 200, {"success": True, "data": {"request_id": "req_user", "status": "queued"}}
        if "/api/v1/queue/req_low" in url:
            return 200, {"success": True, "data": {"status": "failed", "error": "INSUFFICIENT_BALANCE"}}
        if "/api/v1/queue/req_usdt_low" in url:
            return 200, {"success": True, "data": {
                "status": "failed",
                "error": "INSUFFICIENT_USDT_BALANCE: USDT balance is 0.000000, but 0.750000 is required",
            }}
        if "/api/v1/queue/req_user" in url:
            return 200, {"success": True, "data": {"status": "failed", "error": "USER_NOT_FOUND"}}
        return self.fake(method, url, headers, body, timeout)

    def _use_router(self):
        self.fd.set_http_impl(self._router)

    def _methods(self):
        return [c["body"].get("payment_method") for c in self.fake.purchases()]

    def _set_mode(self, mode):
        status, payload = self._admin("/api/admin/fragment-delivery/payment-method", "POST", {"payment_method": mode})
        self.assertEqual(status, 200, payload)

    def test_default_mode_is_auto_and_env_override(self):
        self.assertEqual(self.fd.payment_method_setting(), "auto")
        os.environ["FRAGMENT_PAYMENT_METHOD"] = "ton"
        self.assertEqual(self.fd.payment_method_setting(), "ton")
        os.environ["FRAGMENT_PAYMENT_METHOD"] = ""

    def test_schema_has_payment_method_column(self):
        cols = [str(c).lower() for c in __import__("db_compat").get_table_columns(self.main.conn, "fragment_deliveries")]
        self.assertIn("payment_method", cols)

    def test_explicit_usdt_ton_stars_payload(self):
        self._set_mode("usdt_ton")
        self._order("FDUSDT1")
        res = self.fd.deliver_order("FDUSDT1")
        self.assertTrue(res["ok"], res)
        buys = self.fake.purchases()
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["body"]["payment_method"], "usdt_ton")
        self.assertEqual(self._delivery("FDUSDT1")["payment_method"], "usdt_ton")

    def test_explicit_usdt_ton_does_not_fall_back_on_low_balance(self):
        self._set_mode("usdt_ton")
        self._use_router()
        self.script = {"usdt_ton": "insufficient"}
        self._order("FDUSDT2")
        res = self.fd.deliver_order("FDUSDT2")
        self.assertFalse(res["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])
        self.assertEqual(self._delivery("FDUSDT2")["status"], "failed")

    def test_explicit_ton_stars_and_premium_payload(self):
        self._set_mode("ton")
        self._order("FDTON1")
        self.assertTrue(self.fd.deliver_order("FDTON1")["ok"])
        self._order("FDTON2", pack="Telegram Premium 3 міс")
        self.assertTrue(self.fd.deliver_order("FDTON2")["ok"])
        self.assertEqual(self._methods(), ["ton", "ton"])
        self.assertEqual(self._delivery("FDTON1")["payment_method"], "ton")
        self.assertEqual(self._delivery("FDTON2")["payment_method"], "ton")

    def test_explicit_usdt_ton_premium_payload(self):
        self._set_mode("usdt_ton")
        self._order("FDUPREM1", pack="Telegram Premium 6 міс")
        res = self.fd.deliver_order("FDUPREM1")
        self.assertTrue(res["ok"], res)
        buys = self.fake.purchases()
        self.assertTrue(buys[0]["url"].endswith("/api/v1/premium/buy"))
        self.assertEqual(buys[0]["body"]["payment_method"], "usdt_ton")
        self.assertEqual(self._delivery("FDUPREM1")["payment_method"], "usdt_ton")

    def test_premium_usdt_unsupported_falls_back_to_ton_even_when_forced(self):
        self._set_mode("usdt_ton")
        self._use_router()
        self.script = {"usdt_ton": "unsupported"}
        self._order("FDUPREM2", pack="Telegram Premium 3 міс")
        res = self.fd.deliver_order("FDUPREM2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self._methods(), ["usdt_ton", "ton"])
        self.assertEqual(self._delivery("FDUPREM2")["payment_method"], "ton")

    def test_auto_stars_tries_usdt_first(self):
        self._order("FDAUTO1")
        self.assertTrue(self.fd.deliver_order("FDAUTO1")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])
        self.assertEqual(self._delivery("FDAUTO1")["payment_method"], "usdt_ton")

    def test_auto_falls_back_to_ton_only_on_explicit_insufficient(self):
        self._use_router()
        for i, behaviour in enumerate(("insufficient", "insufficient402")):
            self.script = {"usdt_ton": behaviour}
            oid = f"FDAUTOLOW{i}"
            self._order(oid)
            res = self.fd.deliver_order(oid)
            self.assertTrue(res["ok"], res)
            self.assertEqual(self._delivery(oid)["payment_method"], "ton")
        self.assertEqual(self._methods(), ["usdt_ton", "ton", "usdt_ton", "ton"])

    def test_auto_both_insufficient_goes_manual(self):
        self._use_router()
        self.script = {"usdt_ton": "insufficient", "ton": "insufficient"}
        self._order("FDAUTOLOWBOTH")
        res = self.fd.deliver_order("FDAUTOLOWBOTH")
        self.assertFalse(res["ok"])
        self.assertEqual(self._methods(), ["usdt_ton", "ton"])
        self.assertEqual(self._delivery("FDAUTOLOWBOTH")["status"], "failed")
        self.assertTrue(any("ручна видача" in m for m in self.admin_msgs))

    def test_auto_does_not_fall_back_on_timeout_or_5xx(self):
        self._use_router()
        for i, behaviour in enumerate(("timeout", "http500")):
            self.script = {"usdt_ton": behaviour}
            oid = f"FDAUTOUNC{i}"
            self._order(oid)
            res = self.fd.deliver_order(oid)
            self.assertFalse(res["ok"])
            self.assertEqual(self._delivery(oid)["status"], "uncertain")
        self.assertEqual(self._methods(), ["usdt_ton", "usdt_ton"])

    def test_auto_does_not_fall_back_after_request_accepted(self):
        self._use_router()
        self.script = {"usdt_ton": "queued_then_insufficient"}
        self._order("FDAUTOQ")
        res = self.fd.deliver_order("FDAUTOQ")
        self.assertFalse(res["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])

    def test_auto_does_not_fall_back_on_other_errors(self):
        self._use_router()
        self.script = {"usdt_ton": "user_missing"}
        self._order("FDAUTOUSER")
        self.assertFalse(self.fd.deliver_order("FDAUTOUSER")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])

    def test_auto_premium_tries_usdt_and_falls_back_when_unsupported_or_low(self):
        self._use_router()
        self._order("FDAUTOPREM0", pack="Telegram Premium 3 міс")
        self.assertTrue(self.fd.deliver_order("FDAUTOPREM0")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])
        self.script = {"usdt_ton": "unsupported"}
        self._order("FDAUTOPREM1", pack="Telegram Premium 3 міс")
        self.assertTrue(self.fd.deliver_order("FDAUTOPREM1")["ok"])
        self.script = {"usdt_ton": "insufficient"}
        self._order("FDAUTOPREM2", pack="Telegram Premium 12 міс")
        self.assertTrue(self.fd.deliver_order("FDAUTOPREM2")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton", "usdt_ton", "ton", "usdt_ton", "ton"])
        self.script = {"usdt_ton": "timeout"}
        self._order("FDAUTOPREM3", pack="Telegram Premium 3 міс")
        self.assertFalse(self.fd.deliver_order("FDAUTOPREM3")["ok"])
        self.assertEqual(self._methods()[-1], "usdt_ton")
        self.assertEqual(len(self._methods()), 6)

    def test_auto_uses_live_balances_when_address_configured(self):
        os.environ["FRAGMENT_WALLET_ADDRESS"] = WALLET
        self._use_router()
        self.balances = (0.2, 50.0)   # plenty of USDT, TON only for gas
        self._order("FDBAL1")
        self.assertTrue(self.fd.deliver_order("FDBAL1")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])
        self.fd.reset_wallet_balance_cache()
        self.balances = (30.0, 0.0)   # topped up with TON only
        self._order("FDBAL2")
        self.assertTrue(self.fd.deliver_order("FDBAL2")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton", "ton"])
        self.fd.reset_wallet_balance_cache()
        self.balances = (30.0, 50.0)  # both -> prefer USDT
        self._order("FDBAL3", pack="Telegram Premium 3 міс")
        self.assertTrue(self.fd.deliver_order("FDBAL3")["ok"])
        self.assertEqual(self._methods(), ["usdt_ton", "ton", "usdt_ton"])
        status, payload = self._admin("/api/admin/fragment-delivery")
        self.assertEqual(payload["wallet_balances"], {"ton": 30.0, "usdt": 50.0})
        self.assertTrue(payload["wallet_address_configured"])
        self.fd.reset_wallet_balance_cache()
        self.balances = None          # TON API down -> unknown -> USDT first
        self._order("FDBAL4")
        self.assertTrue(self.fd.deliver_order("FDBAL4")["ok"])
        self.assertEqual(self._methods()[-1], "usdt_ton")

    def test_admin_payment_method_endpoint(self):
        status, _ = self._admin("/api/admin/fragment-delivery/payment-method", "POST", {"payment_method": "ton"}, token=False)
        self.assertEqual(status, 403)
        status, payload = self._admin("/api/admin/fragment-delivery/payment-method", "POST", {"payment_method": "doge"})
        self.assertEqual(status, 400)
        self._set_mode("usdt_ton")
        status, payload = self._admin("/api/admin/fragment-delivery")
        self.assertEqual(status, 200)
        self.assertEqual(payload["payment_method"], "usdt_ton")
        self.assertEqual(payload["payment_method_options"], ["auto", "usdt_ton", "ton"])
        self.assertIsNone(payload["wallet_balances"])
        self._set_mode("auto")
        _, payload = self._admin("/api/admin/fragment-delivery")
        self.assertEqual(payload["payment_method"], "auto")
        blob = json.dumps(payload)
        self.assertNotIn(WORDS, blob)
        self.assertNotIn("word4", blob)

    def test_admin_test_send_with_explicit_payment_method(self):
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50,
                                      "payment_method": "usdt_ton"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["payment_method"], "usdt_ton")
        self.assertIn("USDT (TON)", payload["message"])
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "premium", "amount": 3,
                                      "payment_method": "ton"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["payment_method"], "ton")
        self.assertEqual(self._methods(), ["usdt_ton", "ton"])
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50,
                                      "payment_method": "btc"})
        self.assertEqual(status, 400)
        self.assertEqual(len(self._methods()), 2)
        self._use_router()
        self.script = {"usdt_ton": "insufficient"}
        status, payload = self._admin("/api/admin/fragment/test-send", "POST",
                                     {"recipient_username": "my_self_test", "product_type": "stars", "amount": 50,
                                      "payment_method": "auto"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["payment_method"], "ton")
        self.assertEqual(self._methods()[-2:], ["usdt_ton", "ton"])
        _, st = self._admin("/api/admin/fragment-delivery")
        self.assertTrue(all(d["payment_method"] in ("usdt_ton", "ton") for d in st["recent"] if d["is_test"]))

    def test_miniapp_has_currency_selector(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("fragmentPaymentMethodSwitch", html)
        self.assertIn("Авто (USDT / TON)", html)
        self.assertIn("setFragmentPaymentMethod", html)
        self.assertIn("/api/admin/fragment-delivery/payment-method", html)
        self.assertIn('id="fragmentTestPaymentMethod"', html)
        self.assertIn("payment_method: payMethod", html)
        self.assertIn("d.payment_method === 'usdt_ton'", html)



    # ── wallet_balances(): TonAPI -> TonCenter fallback and the 60 s cache ──
    def _setup_balance_sources(self):
        os.environ["FRAGMENT_WALLET_ADDRESS"] = WALLET
        self.fd.reset_wallet_balance_cache()
        self.calls = []
        self.tonapi_status = 429
        self.toncenter_native = (200, {"ok": True, "result": "498942729"})
        self.toncenter_jettons = (200, {"jetton_wallets": []})
        self.tonapi_ok = None  # (ton, usdt) when TonAPI should succeed
        self.fd.set_http_impl(self._balance_router)

    def _balance_router(self, method, url, headers, body, timeout):
        self.calls.append(url)
        if "tonapi.io" in url:
            if self.tonapi_ok is None:
                return self.tonapi_status, {"error": "rate limit"}
            ton, usdt = self.tonapi_ok
            if url.endswith("/jettons"):
                return 200, {"balances": [{"balance": str(int(round(usdt * 1_000_000))),
                                           "jetton": {"address": USDT_MASTER, "decimals": 6}}]}
            return 200, {"balance": str(int(round(ton * 1_000_000_000)))}
        if "toncenter.com/api/v2/getAddressBalance" in url:
            return self.toncenter_native
        if "toncenter.com/api/v3/jetton/wallets" in url:
            return self.toncenter_jettons
        raise AssertionError(f"unexpected call {method} {url}")

    def _toncenter_calls(self):
        return [u for u in self.calls if "toncenter.com" in u]

    def test_tonapi_429_falls_back_to_toncenter_zero_usdt(self):
        self._setup_balance_sources()
        got = self.fd.wallet_balances()
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got["ton"], 0.498942729)
        self.assertEqual(got["usdt"], 0.0)
        self.assertEqual(got["address"], WALLET)
        self.assertEqual(len(self._toncenter_calls()), 2)

    def test_tonapi_429_falls_back_to_toncenter_nonzero_usdt_raw_master(self):
        self._setup_balance_sources()
        self.toncenter_jettons = (200, {"jetton_wallets": [
            {"address": "0:0000", "balance": "12345678", "jetton": USDT_MASTER_RAW},
        ]})
        got = self.fd.wallet_balances()
        self.assertAlmostEqual(got["ton"], 0.498942729)
        self.assertAlmostEqual(got["usdt"], 12.345678)

    def test_tonapi_429_falls_back_to_toncenter_nonzero_usdt_friendly_master(self):
        self._setup_balance_sources()
        self.toncenter_jettons = (200, {"jetton_wallets": [
            {"balance": "5000000", "jetton": "0:1111111111111111111111111111111111111111111111111111111111111111"},
            {"balance": "2500000", "jetton": USDT_MASTER},
        ]})
        got = self.fd.wallet_balances()
        self.assertAlmostEqual(got["usdt"], 2.5)

    def test_tonapi_timeout_falls_back_to_toncenter(self):
        self._setup_balance_sources()
        original = self._balance_router

        def timing_out(method, url, headers, body, timeout):
            if "tonapi.io" in url:
                self.calls.append(url)
                raise TimeoutError("read timed out")
            return original(method, url, headers, body, timeout)

        self.fd.set_http_impl(timing_out)
        got = self.fd.wallet_balances()
        self.assertAlmostEqual(got["ton"], 0.498942729)

    def test_both_sources_fail_returns_none(self):
        self._setup_balance_sources()
        self.toncenter_native = (500, {"ok": False, "error": "boom"})
        self.assertIsNone(self.fd.wallet_balances())
        self.toncenter_native = (200, {"ok": True, "result": "498942729"})
        self.toncenter_jettons = (429, {})
        self.assertIsNone(self.fd.wallet_balances())

    def test_both_fail_does_not_return_expired_cache(self):
        self._setup_balance_sources()
        self.tonapi_ok = (1.5, 3.0)
        self.assertAlmostEqual(self.fd.wallet_balances()["ton"], 1.5)
        # Age the cache entry past the TTL.
        with self.fd._balance_cache_lock:
            saved_at, value = self.fd._balance_cache[WALLET]
            self.fd._balance_cache[WALLET] = (saved_at - self.fd.BALANCE_CACHE_TTL_SEC - 1, value)
        self.tonapi_ok = None
        self.toncenter_native = (503, {})
        self.assertIsNone(self.fd.wallet_balances())

    def test_success_is_cached_for_60_seconds(self):
        self._setup_balance_sources()
        first = self.fd.wallet_balances()
        n = len(self.calls)
        self.assertGreater(n, 0)
        second = self.fd.wallet_balances()
        self.assertEqual(len(self.calls), n)
        self.assertEqual(first, second)
        self.assertEqual(self.fd.BALANCE_CACHE_TTL_SEC, 60)
        # force=True bypasses the cache.
        self.fd.wallet_balances(force=True)
        self.assertGreater(len(self.calls), n)

    def test_tonapi_success_does_not_call_toncenter(self):
        self._setup_balance_sources()
        self.tonapi_ok = (2.0, 7.0)
        got = self.fd.wallet_balances()
        self.assertEqual((got["ton"], got["usdt"]), (2.0, 7.0))
        self.assertEqual(self._toncenter_calls(), [])


    def test_async_usdt_insufficient_falls_back_to_ton(self):
        self._use_router()
        self.script = {"usdt_ton": "queued_then_usdt_insufficient"}
        self._order("FDAASYNCUSDT")
        res = self.fd.deliver_order("FDAASYNCUSDT")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "delivered")
        self.assertEqual(self._methods(), ["usdt_ton", "ton"])
        delivery = self._delivery("FDAASYNCUSDT")
        self.assertEqual(delivery["status"], "delivered")
        self.assertEqual(delivery["payment_method"], "ton")
        self.assertNotEqual(delivery.get("provider_ref"), "req_usdt_low")

    def test_async_user_not_found_does_not_fall_back_to_ton(self):
        self._use_router()
        self.script = {"usdt_ton": "queued_then_user_missing"}
        self._order("FDAASYNCUSER")
        res = self.fd.deliver_order("FDAASYNCUSER")
        self.assertFalse(res["ok"])
        self.assertEqual(self._methods(), ["usdt_ton"])
        self.assertEqual(self._delivery("FDAASYNCUSER")["status"], "failed")

    def test_toncenter_jettons_429_retries_and_returns_balances(self):
        self._setup_balance_sources()
        self.jetton_hits = 0
        original = self._balance_router

        def flaky(method, url, headers, body, timeout):
            if "toncenter.com/api/v3/jetton/wallets" in url:
                self.jetton_hits += 1
                self.calls.append(url)
                if self.jetton_hits == 1:
                    return 429, {}
                return 200, {"jetton_wallets": [
                    {"balance": "2500000", "jetton": USDT_MASTER},
                ]}
            return original(method, url, headers, body, timeout)

        self.fd.set_http_impl(flaky)
        got = self.fd.wallet_balances()
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got["ton"], 0.498942729)
        self.assertAlmostEqual(got["usdt"], 2.5)
        self.assertEqual(self.jetton_hits, 2)



class FragmentClearTestsTests(FragmentFlowTests):
    """Hide/delete controls for TEST-... rows in the Fragment delivery history."""

    def _insert(self, oid, status):
        self.main.db_exec(
            "INSERT INTO fragment_deliveries (order_id, kind, recipient, quantity, status, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (oid, 'stars', 'someone', 50, status, 1, self.main.created_at_now(), self.main.created_at_now()),
        )

    def _ids(self):
        rows = self.main.db_query("SELECT order_id FROM fragment_deliveries") or []
        return sorted(str(r[0]) for r in rows)

    def _seed(self):
        self._insert('TEST-DONE0001', 'delivered')
        self._insert('TEST-FAIL0002', 'failed')
        self._insert('TEST-MANU0003', 'manual')
        self._insert('TEST-PEND0004', 'pending')
        self._insert('TEST-PROC0005', 'processing')
        self._insert('REAL-ORDER-1', 'delivered')
        self._insert('REAL-ORDER-2', 'failed')
        self._insert('TESTX-LOOKS', 'delivered')
        self._insert('test-lower01', 'delivered')

    def test_delete_all_finished_tests_keeps_real_and_running(self):
        self._seed()
        deleted = self.fd.delete_test_deliveries()
        self.assertEqual(deleted, 3)
        self.assertEqual(self._ids(), sorted([
            'TEST-PEND0004', 'TEST-PROC0005', 'REAL-ORDER-1', 'REAL-ORDER-2', 'TESTX-LOOKS', 'test-lower01',
        ]))
        self.assertEqual(self.fd.delete_test_deliveries(), 0)

    def test_delete_single_test_row(self):
        self._seed()
        self.assertEqual(self.fd.delete_test_deliveries('TEST-DONE0001'), 1)
        self.assertNotIn('TEST-DONE0001', self._ids())
        self.assertIn('TEST-FAIL0002', self._ids())
        # Running test rows are kept even when addressed directly.
        self.assertEqual(self.fd.delete_test_deliveries('TEST-PROC0005'), 0)
        self.assertIn('TEST-PROC0005', self._ids())
        self.assertEqual(self.fd.delete_test_deliveries('TEST-PEND0004'), 0)
        self.assertIn('TEST-PEND0004', self._ids())

    def test_delete_rejects_real_order_id(self):
        self._seed()
        before = self._ids()
        for bad in ('REAL-ORDER-1', 'TESTX-LOOKS', 'test-lower01', ''):
            with self.assertRaises(ValueError, msg=bad):
                self.fd.delete_test_deliveries(bad)
        self.assertEqual(self._ids(), before)
        # Looks like a TEST- id but is passed as a bound parameter, so it matches nothing.
        self.assertEqual(self.fd.delete_test_deliveries("TEST-DONE0001' OR '1'='1"), 0)
        self.assertEqual(self._ids(), before)

    def test_clear_tests_endpoint_requires_admin(self):
        self._seed()
        before = self._ids()
        status, _ = self._admin('/api/admin/fragment/clear-tests', 'POST', {}, token=False)
        self.assertIn(status, (401, 403))
        status, _ = _http_json(f'{self.base}/api/admin/fragment/clear-tests', method='POST', body={},
                              headers={'X-Admin-Token': 'wrong-token'})
        self.assertIn(status, (401, 403))
        self.assertEqual(self._ids(), before)

    def test_clear_tests_endpoint_rejects_non_test_order_id(self):
        self._seed()
        before = self._ids()
        for bad in ('REAL-ORDER-1', 'TESTX-LOOKS', 123):
            status, payload = self._admin('/api/admin/fragment/clear-tests', 'POST', {'order_id': bad})
            self.assertEqual(status, 400, (bad, payload))
            self.assertFalse(payload.get('ok'))
        self.assertEqual(self._ids(), before)

    def test_clear_tests_endpoint_deletes_single_and_all(self):
        self._seed()
        status, payload = self._admin('/api/admin/fragment/clear-tests', 'POST', {'order_id': 'TEST-FAIL0002'})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {'ok': True, 'deleted': 1})
        self.assertNotIn('TEST-FAIL0002', self._ids())
        status, payload = self._admin('/api/admin/fragment/clear-tests', 'POST', {'order_id': 'TEST-PROC0005'})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['deleted'], 0)
        status, payload = self._admin('/api/admin/fragment/clear-tests', 'POST', {})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {'ok': True, 'deleted': 2})
        self.assertEqual(self._ids(), sorted([
            'TEST-PEND0004', 'TEST-PROC0005', 'REAL-ORDER-1', 'REAL-ORDER-2', 'TESTX-LOOKS', 'test-lower01',
        ]))
        _, st = self._admin('/api/admin/fragment-delivery')
        self.assertEqual(sorted(d['order_id'] for d in st['recent']), self._ids())

    def test_miniapp_has_test_hide_and_delete_controls(self):
        html = (ROOT / 'miniapp.html').read_text(encoding='utf-8')
        self.assertIn('Приховати тести', html)
        self.assertIn('Показати тести', html)
        self.assertIn('Очистити тести', html)
        self.assertIn('nezuko_hide_frag_tests', html)
        self.assertIn('/api/admin/fragment/clear-tests', html)
        self.assertIn('deleteFragmentTestEntry', html)


if __name__ == "__main__":
    unittest.main()
