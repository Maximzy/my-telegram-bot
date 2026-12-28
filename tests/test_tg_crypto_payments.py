#!/usr/bin/env python3
"""Telegram crypto wallets, live rates, Fragment prices, and checkout."""
from __future__ import annotations

import base64
import json
import os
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
USER_ID = 884201
USER_B = 884202
USER_C = 884203
USER_D = 884204
STARS_PACK = "⭐ 100 Зірок Telegram"
PREMIUM_PACK = "Telegram Premium 3 міс"
GRAM_ADDR = "EQAREREREREREREREREREREREREREREREREREREREREREeYT"
USDT_ADDR = "UQAiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIsAH"
TRON_ADDR = "TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf"
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

STARS_HTML = """
<script>ajInit({"state":{"tonRate":0.74}});</script>
<label><input type="radio" class="radio" name="stars" value="50" checked>
<div class="tm-value icon-before icon-usd">0.75</div>
<div class="tm-radio-desc wide-only icon-before icon-ton">1<span class="mini-frac">.0080</span></div>
</label>
<label><input type="radio" class="radio" name="stars" value="100">
<div class="tm-value icon-before icon-usd">1.50</div>
<div class="tm-radio-desc wide-only icon-before icon-ton">2<span class="mini-frac">.0160</span></div>
</label>
"""

PREMIUM_HTML = """
<script>ajInit({"state":{"tonRate":0.74}});</script>
<label><input type="radio" class="radio" name="months" value="12" checked>
<div class="tm-value icon-before icon-ton">38<span class="mini-frac">.96</span></div>
<div class="tm-radio-desc">&#036;28.99</div></label>
<label><input type="radio" class="radio" name="months" value="6">
<div class="tm-value icon-before icon-ton">21<span class="mini-frac">.49</span></div>
<div class="tm-radio-desc">&#036;15.99</div></label>
<label><input type="radio" class="radio" name="months" value="3">
<div class="tm-value icon-before icon-ton">16<span class="mini-frac">.11</span></div>
<div class="tm-radio-desc">&#036;11.99</div></label>
"""


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Crypto", "username": "cryptouser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEcrypto",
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


class RateAndFragmentUnitTests(unittest.TestCase):
    def setUp(self):
        import crypto_rates
        import fragment_prices

        self.rates = crypto_rates
        self.fragment = fragment_prices
        self.rates.reset_cache()
        self.fragment.reset_cache()
        self.rates.set_fetch_impl(None)
        self.fragment.set_fetch_impl(None)
        self.fragment.set_persist_hooks(None, None)

    def tearDown(self):
        self.rates.set_fetch_impl(None)
        self.fragment.set_fetch_impl(None)
        self.fragment.set_persist_hooks(None, None)
        self.rates.reset_cache()
        self.fragment.reset_cache()

    def test_usdt_rate_uses_fallback_when_primary_fails(self):
        calls = []

        def fake_get(url, timeout=4.5):
            calls.append(url)
            if "binance.com" in url:
                raise TimeoutError("binance down")
            if "coingecko.com" in url and "tether" in url:
                return json.dumps({"tether": {"uah": 41.5, "usd": 1}})
            raise AssertionError(url)

        self.rates.set_fetch_impl(fake_get)
        info = self.rates.get_usdt_uah(force=True)
        self.assertTrue(info["available"])
        self.assertEqual(info["rate"], 41.5)
        self.assertEqual(info["source"], "coingecko")
        self.assertTrue(any("binance.com" in u for u in calls))

    def test_rates_unavailable_when_all_sources_fail(self):
        def fake_get(url, timeout=4.5):
            raise TimeoutError("offline")

        self.rates.set_fetch_impl(fake_get)
        rates = self.rates.get_rates(force=True)
        self.assertFalse(rates["usdt_available"])
        self.assertFalse(rates["gram_available"])
        quote = self.rates.quote_crypto_from_uah(176, "USDT_TON", rates=rates)
        self.assertFalse(quote["ok"])
        self.assertIn("недоступн", quote["error"].lower())

    def test_rate_cache_avoids_repeat_http(self):
        calls = {"n": 0}

        def fake_get(url, timeout=4.5):
            calls["n"] += 1
            if "USDTUAH" in url:
                return json.dumps({"symbol": "USDTUAH", "price": "42.10"})
            if "tokens=ton" in url:
                return json.dumps({"rates": {"TON": {"prices": {"USD": 0.75, "UAH": 31.5}}}})
            if "the-open-network" in url:
                return json.dumps({"the-open-network": {"usd": 0.75, "uah": 31.5}})
            raise TimeoutError(url)

        self.rates.set_fetch_impl(fake_get)
        first = self.rates.get_rates(force=True)
        n_after_first = calls["n"]
        second = self.rates.get_rates(force=False)
        self.assertEqual(first["usdt_uah"]["rate"], 42.10)
        self.assertEqual(second["usdt_uah"]["rate"], 42.10)
        self.assertEqual(calls["n"], n_after_first)

    def test_gram_binance_uses_gramusdt_ticker(self):
        calls = []

        def fake_get(url, timeout=4.5):
            calls.append(url)
            if "symbol=GRAMUSDT" in url:
                return json.dumps({"symbol": "GRAMUSDT", "price": "0.707"})
            raise AssertionError(url)

        self.rates.set_fetch_impl(fake_get)
        info = self.rates._fetch_gram_usd_binance()
        self.assertTrue(info["available"])
        self.assertEqual(info["rate"], 0.707)
        self.assertEqual(info["source"], "binance")
        self.assertEqual(len(calls), 1)
        self.assertIn("GRAMUSDT", calls[0])
        self.assertNotIn("TONUSDT", calls[0])

    def test_gram_usd_prefers_binance_gramusdt_then_falls_back(self):
        calls = []

        def binance_ok(url, timeout=4.5):
            calls.append(url)
            if "symbol=GRAMUSDT" in url:
                return json.dumps({"price": "0.707"})
            if "TONUSDT" in url:
                return json.dumps({"price": "1.60"})
            if "tokens=ton" in url:
                return json.dumps({"rates": {"TON": {"prices": {"USD": 0.70}}}})
            if "the-open-network" in url:
                return json.dumps({"the-open-network": {"usd": 0.70}})
            raise AssertionError(url)

        self.rates.set_fetch_impl(binance_ok)
        info = self.rates.get_gram_usd(force=True)
        self.assertTrue(info["available"])
        self.assertEqual(info["source"], "binance")
        self.assertEqual(info["rate"], 0.707)
        self.assertTrue(calls)
        self.assertIn("GRAMUSDT", calls[0])
        self.assertFalse(any("TONUSDT" in u for u in calls))
        self.assertFalse(any("tokens=ton" in u or "the-open-network" in u for u in calls))

        self.rates.reset_cache()
        calls.clear()

        def binance_down_tonapi_ok(url, timeout=4.5):
            calls.append(url)
            if "binance.com" in url:
                raise TimeoutError("binance down")
            if "tokens=ton" in url:
                return json.dumps({"rates": {"TON": {"prices": {"USD": 0.70}}}})
            raise AssertionError(url)

        self.rates.set_fetch_impl(binance_down_tonapi_ok)
        fallback = self.rates.get_gram_usd(force=True)
        self.assertTrue(fallback["available"])
        self.assertEqual(fallback["source"], "tonapi")
        self.assertEqual(fallback["rate"], 0.70)
        self.assertIn("GRAMUSDT", calls[0])
        self.assertTrue(any("tokens=ton" in u for u in calls))

        self.rates.reset_cache()
        calls.clear()

        def binance_and_tonapi_down(url, timeout=4.5):
            calls.append(url)
            if "binance.com" in url or "tonapi.io" in url:
                raise TimeoutError("down")
            if "the-open-network" in url:
                return json.dumps({"the-open-network": {"usd": 0.71}})
            raise AssertionError(url)

        self.rates.set_fetch_impl(binance_and_tonapi_down)
        last = self.rates.get_gram_usd(force=True)
        self.assertTrue(last["available"])
        self.assertEqual(last["source"], "coingecko")
        self.assertEqual(last["rate"], 0.71)
        self.assertIn("GRAMUSDT", calls[0])
        self.assertTrue(any("tokens=ton" in u for u in calls))
        self.assertTrue(any("the-open-network" in u for u in calls))

    def test_usdt_and_gram_rounding_up(self):
        self.assertEqual(str(self.rates.round_up_usdt(4.241)), "4.25")
        self.assertEqual(str(self.rates.round_up_usdt(4.25)), "4.25")
        self.assertEqual(str(self.rates.round_up_gram(18.741, 30)), "18.75")
        self.assertEqual(str(self.rates.round_up_gram(1.231, 40)), "1.24")

    def test_fragment_html_parsing_and_network_fallback(self):
        stars = self.fragment.parse_stars_html(STARS_HTML)
        premium = self.fragment.parse_premium_html(PREMIUM_HTML)
        self.assertAlmostEqual(stars["usd_per_star"], 0.015)
        self.assertAlmostEqual(stars["usd_per_100"], 1.5)
        self.assertEqual(premium[3]["usd"], 11.99)
        self.assertEqual(premium[6]["ton"], 21.49)
        self.assertEqual(self.fragment.parse_ton_rate(STARS_HTML), 0.74)

        def ok_get(url, timeout=4.5):
            if "stars" in url:
                return STARS_HTML
            if "premium" in url:
                return PREMIUM_HTML
            raise AssertionError(url)

        self.fragment.set_fetch_impl(ok_get)
        snap = self.fragment.fetch_fragment_prices(force=True)
        self.assertTrue(snap["fragment_available"])
        self.assertEqual(snap["premium"]["12"]["usd"], 28.99)

        def fail_get(url, timeout=4.5):
            raise TimeoutError("fragment down")

        self.fragment.set_fetch_impl(fail_get)
        stale = self.fragment.fetch_fragment_prices(force=True)
        self.assertTrue(stale["fragment_available"])
        self.assertTrue(stale.get("stale"))

        self.fragment.reset_cache()
        missing = self.fragment.fetch_fragment_prices(force=True)
        self.assertFalse(missing["fragment_available"])

        expired = {
            "ok": True,
            "fragment_available": True,
            "stars": {"usd_per_star": 0.015},
            "premium": {"3": {"usd": 11.99}, "6": {"usd": 15.99}, "12": {"usd": 28.99}},
            "updated_at": 1,
        }
        self.fragment.set_persist_hooks(loader=lambda: json.dumps(expired), saver=None)
        self.fragment.reset_cache()
        stale = self.fragment.fetch_fragment_prices(force=True)
        self.assertFalse(stale["fragment_available"])


class TelegramCryptoCheckoutTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    token = None
    tg_calls = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = "/tmp/nezuko-tg-crypto-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import crypto_rates
        import fragment_prices

        cls.main = main_mod
        cls.rates = crypto_rates
        cls.fragment = fragment_prices
        cls.tg_calls = []

        def fake_tg(method, fields=None, files=None, timeout=8):
            cls.tg_calls.append({"method": method, "fields": dict(fields or {}), "files": files or {}})
            return True

        main_mod._tg_api_request = fake_tg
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
        cls.main.reset_rate_limits()

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
        if cls.main:
            cls.main.reset_rate_limits()
        cls.rates.set_fetch_impl(None)
        cls.fragment.set_fetch_impl(None)

    def setUp(self):
        type(self).tg_calls = []
        self.main.reset_rate_limits()
        self.main.invalidate_all_read_caches()
        self.main.set_setting("stars_rate", "0.8")
        self.main.set_setting("tg_stars_min", "50")
        self.main.set_setting("tg_stars_max", "200")
        self.main.set_setting("prem_3m_price", "555")
        self.main.set_setting("fragment_auto_price_enabled", "0")
        self.main.set_setting("fragment_markup_pct", "0")
        self.main.db_exec("DELETE FROM crypto_wallets")
        self.main._ensure_crypto_wallet_rows()
        self.rates.reset_cache()
        self.fragment.reset_cache()
        self._install_rate_mocks()

    def tearDown(self):
        self.rates.set_fetch_impl(None)
        self.fragment.set_fetch_impl(None)
        self.fragment.set_persist_hooks(None, None)

    def _install_rate_mocks(self, usdt=40.0, gram_usd=0.75, fail=False):
        def fake_rates(url, timeout=4.5):
            if fail:
                raise TimeoutError("offline")
            if "USDTUAH" in url:
                return json.dumps({"price": str(usdt)})
            if "GRAMUSDT" in url:
                return json.dumps({"price": str(gram_usd)})
            if "tokens=ton" in url:
                return json.dumps({"rates": {"TON": {"prices": {"USD": gram_usd, "UAH": gram_usd * usdt}}}})
            if "the-open-network" in url:
                return json.dumps({"the-open-network": {"usd": gram_usd, "uah": gram_usd * usdt}})
            raise TimeoutError(url)

        def fake_fragment(url, timeout=4.5):
            if fail:
                raise TimeoutError("fragment offline")
            if "stars" in url:
                return STARS_HTML
            if "premium" in url:
                return PREMIUM_HTML
            raise TimeoutError(url)

        self.rates.set_fetch_impl(fake_rates)
        self.fragment.set_fetch_impl(fake_fragment)

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def _user(self, path, user_id=USER_ID, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def _save_wallets(self, gram=True, usdt=True):
        if gram:
            status, payload = self._admin(
                "/api/admin/save-crypto-wallet",
                method="POST",
                body={"code": "GRAM", "address": GRAM_ADDR, "memo": "stars", "enabled": True},
            )
            self.assertEqual(status, 200, payload)
        if usdt:
            status, payload = self._admin(
                "/api/admin/save-crypto-wallet",
                method="POST",
                body={"code": "USDT_TON", "address": USDT_ADDR, "memo": "", "enabled": True},
            )
            self.assertEqual(status, 200, payload)

    def _upload_png(self, user_id=USER_ID):
        status, uploaded = self._user(
            "/api/upload-receipt",
            user_id,
            method="POST",
            body={"receipt_image": base64.b64encode(PNG_BYTES).decode("ascii"), "receipt_mime": "image/png"},
        )
        self.assertEqual(status, 200, uploaded)
        return uploaded["receipt_id"]

    def test_admin_wallet_crud_requires_admin_and_toggles(self):
        status, payload = _http_json(f"{self.base}/api/admin/crypto-wallets")
        self.assertEqual(status, 403, payload)
        status, payload = _http_json(
            f"{self.base}/api/admin/save-crypto-wallet",
            method="POST",
            body={"code": "GRAM", "address": GRAM_ADDR, "enabled": True},
        )
        self.assertEqual(status, 403, payload)

        status, payload = self._admin(
            "/api/admin/save-crypto-wallet",
            method="POST",
            body={"code": "GRAM", "address": "short", "enabled": True},
        )
        self.assertEqual(status, 400, payload)

        self._save_wallets()
        status, payload = self._admin("/api/admin/crypto-wallets")
        self.assertEqual(status, 200, payload)
        codes = {w["code"]: w for w in payload["wallets"]}
        self.assertEqual(codes["GRAM"]["address"], GRAM_ADDR)
        self.assertTrue(codes["GRAM"]["enabled"])
        self.assertEqual(codes["USDT_TON"]["address"], USDT_ADDR)

        status, payload = self._admin("/api/admin/toggle-crypto-wallet", method="POST", body={"code": "GRAM"})
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload.get("enabled"))
        status, options = _http_json(f"{self.base}/api/tg/payment_options")
        self.assertEqual(status, 200, options)
        public_codes = [w["code"] for w in options.get("crypto_wallets") or []]
        self.assertNotIn("GRAM", public_codes)
        self.assertIn("USDT_TON", public_codes)

    def test_payment_options_include_cards_and_live_rates(self):
        self._save_wallets()
        status, payload = _http_json(f"{self.base}/api/tg/payment_options")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("cards"))
        wallets = {w["code"]: w for w in payload.get("crypto_wallets") or []}
        self.assertTrue(wallets["USDT_TON"]["available"])
        self.assertEqual(wallets["USDT_TON"]["rate_uah"], 40.0)
        self.assertAlmostEqual(wallets["GRAM"]["rate_uah"], 30.0)
        self.assertEqual(wallets["GRAM"]["network"], "TON")

    def test_crypto_unavailable_when_rates_fail_but_card_checkout_works(self):
        self._save_wallets()
        self._install_rate_mocks(fail=True)
        self.rates.reset_cache()
        status, options = _http_json(f"{self.base}/api/tg/payment_options")
        self.assertEqual(status, 200, options)
        wallets = options.get("crypto_wallets") or []
        self.assertTrue(wallets)
        self.assertFalse(any(w.get("available") for w in wallets))
        receipt_id = self._upload_png()
        status, payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "username": "cryptouser",
                "pack": STARS_PACK,
                "tg_tag": "@cryptouser",
                "payment_method": "crypto_usdt_ton",
                "receipt_id": receipt_id,
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("недоступн", (payload.get("error") or "").lower())

        status, card_order = self._user(
            "/api/submit-tg-order",
            USER_B,
            method="POST",
            body={
                "user_id": USER_B,
                "username": "cryptouser",
                "pack": STARS_PACK,
                "tg_tag": "@carduser",
            },
        )
        self.assertEqual(status, 200, card_order)
        self.assertTrue(card_order.get("ok"), card_order)

    def test_stars_and_premium_crypto_orders_ignore_spoofed_amount(self):
        self._save_wallets()
        receipt_id = self._upload_png(USER_C)
        status, stars = self._user(
            "/api/submit-tg-order",
            USER_C,
            method="POST",
            body={
                "user_id": USER_C,
                "username": "cryptouser",
                "pack": STARS_PACK,
                "tg_tag": "@starsuser",
                "payment_method": "crypto_usdt_ton",
                "crypto_amount": "0.01",
                "crypto_rate_uah": "1",
                "receipt_id": receipt_id,
                "crypto_tx_hash": "abcd1234ef",
            },
        )
        self.assertEqual(status, 200, stars)
        row = self.main.db_query_one(
            "SELECT payment_method, crypto_currency, crypto_amount, crypto_rate_uah, crypto_wallet_address, amount, crypto_tx_hash FROM orders WHERE id=?",
            (stars["order_id"],),
        )
        self.assertEqual(row[0], "crypto_usdt_ton")
        self.assertEqual(row[1], "USDT_TON")
        self.assertEqual(row[2], "2.00")  # 80 UAH / 40 = 2.00
        self.assertEqual(float(row[3]), 40.0)
        self.assertEqual(row[4], USDT_ADDR)
        self.assertEqual(str(row[5]), "80")
        self.assertEqual(row[6], "abcd1234ef")

        photo = [c for c in self.tg_calls if c["method"] == "sendPhoto"]
        self.assertTrue(photo, self.tg_calls)
        caption = photo[0]["fields"].get("caption") or ""
        self.assertIn("USDT (TON)", caption)
        self.assertIn("2.00 USDT", caption)

        receipt_b = self._upload_png(USER_D)
        status, prem = self._user(
            "/api/submit-tg-order",
            USER_D,
            method="POST",
            body={
                "user_id": USER_D,
                "username": "cryptouser",
                "pack": PREMIUM_PACK,
                "tg_tag": "@premuser",
                "payment_method": "crypto_gram",
                "crypto_amount": "1",
                "receipt_id": receipt_b,
            },
        )
        self.assertEqual(status, 200, prem)
        prow = self.main.db_query_one(
            "SELECT payment_method, crypto_currency, crypto_amount, crypto_wallet_address FROM orders WHERE id=?",
            (prem["order_id"],),
        )
        self.assertEqual(prow[0], "crypto_gram")
        self.assertEqual(prow[1], "GRAM")
        # 555 UAH / 30 UAH per GRAM = 18.50 GRAM
        self.assertEqual(prow[2], "18.50")
        self.assertEqual(prow[3], GRAM_ADDR)

        status, orders = self._admin("/api/admin/search-orders?status=pending&limit=50")
        self.assertEqual(status, 200, orders)
        match = [o for o in orders.get("orders") or [] if o.get("id") == stars["order_id"]]
        self.assertTrue(match, orders)
        self.assertIn("USDT (TON)", match[0].get("crypto_label") or match[0].get("payment_bank") or "")

    def test_referral_balance_reduces_crypto_amount_and_full_cover_skips_wallet(self):
        self._save_wallets()
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (USER_ID, 20, 20, 0, self.main.created_at_now()),
        )
        receipt_id = self._upload_png()
        status, payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "username": "cryptouser",
                "pack": STARS_PACK,
                "tg_tag": "@refuser",
                "payment_method": "crypto_usdt_ton",
                "use_referral_balance": True,
                "referral_uah": 20,
                "receipt_id": receipt_id,
            },
        )
        self.assertEqual(status, 200, payload)
        row = self.main.db_query_one(
            "SELECT amount, referral_paid_uah, crypto_amount FROM orders WHERE id=?",
            (payload["order_id"],),
        )
        self.assertEqual(float(row[1]), 20)
        self.assertEqual(str(row[0]), "60")
        self.assertEqual(row[2], "1.50")  # 60 / 40

        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (USER_B, 80, 80, 0, self.main.created_at_now()),
        )
        status, full = self._user(
            "/api/submit-tg-order",
            USER_B,
            method="POST",
            body={
                "user_id": USER_B,
                "username": "cryptouser",
                "pack": STARS_PACK,
                "tg_tag": "@fullref",
                "payment_method": "crypto_gram",
                "use_referral_balance": True,
            },
        )
        self.assertEqual(status, 200, full)
        self.assertTrue(full.get("fully_covered_by_referral"), full)
        frow = self.main.db_query_one(
            "SELECT amount, payment_card_id, crypto_amount FROM orders WHERE id=?",
            (full["order_id"],),
        )
        self.assertEqual(str(frow[0]), "0")
        self.assertEqual(frow[1], "referral")

    def test_fragment_markup_changes_crypto_quote_and_falls_back(self):
        self._save_wallets()
        status, saved = self._admin(
            "/api/admin/save-fragment-pricing",
            method="POST",
            body={"enabled": True, "markup_pct": 10},
        )
        self.assertEqual(status, 200, saved)
        status, cfg = _http_json(f"{self.base}/api/tg-config")
        self.assertEqual(status, 200, cfg)
        # 100 stars * $0.015 * 40 UAH * 1.10 = 66 UAH
        self.assertEqual(int(cfg.get("stars_rate") * 100), 66)
        receipt_id = self._upload_png()
        status, payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "pack": STARS_PACK,
                "tg_tag": "@fraguser",
                "payment_method": "crypto_usdt_ton",
                "receipt_id": receipt_id,
            },
        )
        self.assertEqual(status, 200, payload)
        row = self.main.db_query_one("SELECT amount, crypto_amount FROM orders WHERE id=?", (payload["order_id"],))
        self.assertEqual(str(row[0]), "66")
        self.assertEqual(row[1], "1.65")  # $1.50 * 1.10

        self.fragment.set_fetch_impl(lambda url, timeout=4.5: (_ for _ in ()).throw(TimeoutError("down")))
        self.fragment.reset_cache()
        self.main.db_exec("DELETE FROM settings WHERE key='fragment_prices_cache'")
        self.main.invalidate_settings_cache("fragment_prices_cache")
        status, cfg2 = _http_json(f"{self.base}/api/tg-config")
        self.assertEqual(status, 200, cfg2)
        self.assertEqual(float(cfg2.get("stars_rate")), 0.8)

    def test_uah_card_tg_checkout_still_works(self):
        status, payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "username": "cryptouser",
                "pack": PREMIUM_PACK,
                "tg_tag": "@cardprem",
                "payment_method": "card",
            },
        )
        self.assertEqual(status, 200, payload)
        row = self.main.db_query_one(
            "SELECT payment_bank, payment_method, crypto_currency, amount FROM orders WHERE id=?",
            (payload["order_id"],),
        )
        self.assertTrue(row[0])
        self.assertIn(row[1], ("card", None, ""))
        self.assertFalse(row[2])
        self.assertEqual(str(row[3]), "555")

    def test_miniapp_contains_crypto_and_fragment_ui(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Crypto Wallets (Telegram)", html)
        self.assertIn("Крипта (GRAM / USDT TON)", html)
        self.assertIn("Мережа: TON", html)
        self.assertIn("/api/tg/payment_options", html)
        self.assertIn("Оновити з Fragment", html)
        self.assertIn("Рахувати від ціни Fragment + націнка %", html)
        self.assertIn("tg_stars.png", html)
        self.assertIn("tg_premium.png", html)
        self.assertIn('data-i18n="pay_crypto"', html)
        self.assertIn('data-i18n="ton_network"', html)
        self.assertIn('"pay_crypto": "💎 Crypto (GRAM / USDT TON)"', html)

    def test_rejects_tron_address_unknown_method_and_nan_markup(self):
        status, payload = self._admin(
            "/api/admin/save-crypto-wallet",
            method="POST",
            body={"code": "GRAM", "address": TRON_ADDR, "enabled": True},
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("TON", payload.get("error") or "")

        status, payload = self._admin(
            "/api/admin/save-crypto-wallet",
            method="POST",
            body={"code": "USDT_TON", "address": "not-a-wallet-address-at-all", "enabled": True},
        )
        self.assertEqual(status, 400, payload)

        status, payload = self._admin(
            "/api/admin/save-fragment-pricing",
            method="POST",
            body={"enabled": True, "markup_pct": "NaN"},
        )
        self.assertEqual(status, 400, payload)

        status, payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "pack": STARS_PACK,
                "tg_tag": "@badmethod",
                "payment_method": "crypto_btc",
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("спосіб оплати", payload.get("error") or "")


if __name__ == "__main__":
    unittest.main()
