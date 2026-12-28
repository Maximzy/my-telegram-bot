#!/usr/bin/env python3
"""Gift certificates: issuance, redeem, spend-only balance, auth, and races."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
BUYER = 771001
OTHER = 771002
SPENDER = 771003
PLAYER_ID = "5123456789"
PACK_40 = "60 UC - 40 грн"


def _init_data(user_id):
    user = json.dumps({"id": user_id, "first_name": "G", "username": f"g{user_id}"}, separators=(",", ":"))
    return build_telegram_init_data(
        {"auth_date": str(int(time.time())), "query_id": "AAEgift", "user": user},
        BOT_TOKEN,
    )


class GiftCertificateTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    gifts = None
    admin_token = ""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
        os.environ.setdefault("ADMIN_PASSWORD", ADMIN_PASSWORD)
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("OWNER_ID", "1440236609")
        os.environ.setdefault("DATA_DIR", "/tmp/gift-cert-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import gift_certificates as gift_mod

        cls.main = main_mod
        cls.gifts = gift_mod
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        _, payload = cls.req_raw("/api/admin/auth", method="POST", body={"password": ADMIN_PASSWORD})
        cls.admin_token = payload.get("token") or ""

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    @classmethod
    def req_raw(cls, path, method="GET", body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(cls.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {"raw": raw}
            return exc.code, payload

    def req(self, path, method="GET", body=None, user=None, admin=False):
        headers = {}
        if user:
            headers["X-Telegram-Init-Data"] = _init_data(user)
        if admin:
            headers["X-Admin-Token"] = self.admin_token
        return self.req_raw(path, method=method, body=body, headers=headers)

    def setUp(self):
        self.main.reset_rate_limits()
        m = self.main
        for uid in (BUYER, OTHER, SPENDER):
            m.db_exec("DELETE FROM gift_balances WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM gift_redeem_attempts WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM gift_certificates WHERE buyer_id=? OR redeemed_by=?", (uid, uid))
            m.db_exec("DELETE FROM orders WHERE chat_id=?", (uid,))
            m.db_exec("DELETE FROM gift_order_holds WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM referral_balances WHERE user_id=?", (uid,))

    def _paid_cert_order(self, order_id, buyer, amount=100):
        pack = self.gifts.pack_name(amount)
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_verified) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (order_id, "buyer", pack, "pending", buyer, str(buyer), "2026-12-28 12:00:00", str(amount), 1),
        )

    def _issue(self, order_id, buyer, amount=100):
        self._paid_cert_order(order_id, buyer, amount)
        result = self.gifts.issue_for_paid_order(order_id, buyer_id=buyer, amount_uah=amount)
        self.assertTrue(result.get("ok"), result)
        return result

    def test_code_format_and_alphabet(self):
        seen = set()
        for _ in range(40):
            code = self.gifts.generate_code()
            self.assertRegex(code, r"^NZK-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
            self.assertNotRegex(code, r"[01OI]")
            seen.add(code)
        self.assertGreater(len(seen), 30)
        self.assertTrue(self.gifts.CODE_RE.match("NZK-ABCD-EFGH"))
        self.assertFalse(self.gifts.CODE_RE.match("NZK-AB0D-EFGH"))
        self.assertFalse(self.gifts.CODE_RE.match("NZK-AB1D-EFGH"))

    def test_idempotent_issuance(self):
        first = self._issue("GIFTIDEM1", BUYER, 200)
        second = self.gifts.issue_for_paid_order("GIFTIDEM1", buyer_id=BUYER, amount_uah=200)
        self.assertTrue(second.get("ok"), second)
        self.assertFalse(second.get("created"))
        self.assertEqual(first["code"], second["code"])
        rows = self.main.db_query("SELECT code FROM gift_certificates WHERE order_id=?", ("GIFTIDEM1",))
        self.assertEqual(len(rows), 1)

    def test_unpaid_order_does_not_issue(self):
        pack = self.gifts.pack_name(100)
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_verified) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("GIFTUNPAID", "buyer", pack, "pending", BUYER, str(BUYER), "2026-12-28 12:00:00", "100", 0),
        )
        result = self.gifts.issue_for_paid_order("GIFTUNPAID")
        self.assertFalse(result.get("ok"))
        self.assertIsNone(self.gifts.get_by_order("GIFTUNPAID"))

    def test_single_use_redeem(self):
        issued = self._issue("GIFTONCE1", BUYER, 100)
        first = self.gifts.redeem(OTHER, issued["code"])
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(first.get("amount_uah"), 100)
        self.assertEqual(self.gifts.get_balance(OTHER), 100)
        second = self.gifts.redeem(SPENDER, issued["code"])
        self.assertFalse(second.get("ok"))
        self.assertEqual(self.gifts.get_balance(SPENDER), 0)
        self.assertEqual(self.gifts.get_balance(OTHER), 100)

    def test_concurrent_double_redeem(self):
        issued = self._issue("GIFTRACE1", BUYER, 500)
        code = issued["code"]
        results = []

        def _redeem(uid):
            results.append(self.gifts.redeem(uid, code))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(_redeem, (OTHER, SPENDER)))
        wins = [r for r in results if r.get("ok")]
        losses = [r for r in results if not r.get("ok")]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(losses), 1, results)
        total = self.gifts.get_balance(OTHER) + self.gifts.get_balance(SPENDER)
        self.assertEqual(total, 500)
        row = self.main.db_query_one("SELECT status FROM gift_certificates WHERE code=?", (code,))
        self.assertEqual(row[0], "redeemed")

    def test_expired_and_disabled_codes(self):
        issued = self._issue("GIFTEXP1", BUYER, 100)
        self.main.db_exec(
            "UPDATE gift_certificates SET expires_at=? WHERE code=?",
            ("2020-01-01 00:00:00", issued["code"]),
        )
        expired = self.gifts.redeem(OTHER, issued["code"])
        self.assertFalse(expired.get("ok"))
        self.assertIn("закінчився", expired.get("error") or "")
        self.assertEqual(self.gifts.get_balance(OTHER), 0)

        issued2 = self._issue("GIFTDIS1", BUYER, 200)
        disabled = self.gifts.admin_disable(issued2["code"])
        self.assertTrue(disabled.get("ok"), disabled)
        redeem = self.gifts.redeem(OTHER, issued2["code"])
        self.assertFalse(redeem.get("ok"))
        self.assertIn("вимкнено", redeem.get("error") or "")

    def test_bruteforce_pause(self):
        for i in range(5):
            result = self.gifts.redeem(OTHER, f"NZK-AAAA-AAA{i}")
            self.assertFalse(result.get("ok"), result)
        paused = self.gifts.redeem(OTHER, "NZK-BBBB-CCCC")
        self.assertFalse(paused.get("ok"))
        self.assertTrue(paused.get("paused"), paused)
        self.assertIn("Зачекайте", paused.get("error") or "")
        status, payload = self.req(
            "/api/gift-certificates/redeem",
            method="POST",
            body={"user_id": OTHER, "code": "NZK-BBBB-CCCC"},
            user=OTHER,
        )
        self.assertEqual(status, 429, payload)
        self.assertTrue(payload.get("paused"))

    def test_paused_redeem_hides_code_status(self):
        used = self._issue("GIFTPAUSEU", BUYER, 100)
        first = self.gifts.redeem(BUYER, used["code"])
        self.assertTrue(first.get("ok"), first)
        disabled_cert = self._issue("GIFTPAUSED", BUYER, 200)
        disabled = self.gifts.admin_disable(disabled_cert["code"])
        self.assertTrue(disabled.get("ok"), disabled)

        for i in range(5):
            failed = self.gifts.redeem(OTHER, f"NZK-EEEE-EEE{i}")
            self.assertFalse(failed.get("ok"), failed)

        leaks = ("не знайдено", "вимкнено", "використано", "закінчився", "Невірний код")
        errors = []
        for code in ("NZK-FFFF-GGGG", used["code"], disabled_cert["code"], "bad-code"):
            result = self.gifts.redeem(OTHER, code)
            self.assertFalse(result.get("ok"), result)
            self.assertTrue(result.get("paused"), result)
            err = result.get("error") or ""
            errors.append(err)
            for leak in leaks:
                self.assertNotIn(leak, err, result)
        self.assertEqual(len(set(errors)), 1, errors)

        api_errors = []
        for code in ("NZK-FFFF-GGGG", used["code"], disabled_cert["code"]):
            status, payload = self.req(
                "/api/gift-certificates/redeem",
                method="POST",
                body={"user_id": OTHER, "code": code},
                user=OTHER,
            )
            self.assertEqual(status, 429, payload)
            self.assertTrue(payload.get("paused"), payload)
            err = payload.get("error") or ""
            api_errors.append(err)
            for leak in leaks:
                self.assertNotIn(leak, err, payload)
        self.assertEqual(len(set(api_errors)), 1, api_errors)
        self.assertEqual(api_errors[0], errors[0])

    def test_spend_only_no_withdraw_and_no_buying_certs(self):
        self.main.db_exec(
            "INSERT OR REPLACE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
            (SPENDER, 150, "2026-12-28 12:00:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (SPENDER, 80, 80, 0, "2026-12-28 12:00:00"),
        )
        status, payload = self.req(
            "/api/referral-withdraw",
            method="POST",
            body={"user_id": SPENDER, "card_number": "4111111111111111"},
            user=SPENDER,
        )
        self.assertIn(status, (200, 400, 403, 409))
        self.assertEqual(self.gifts.get_balance(SPENDER), 150)
        status, payload = self.req(
            "/api/gift-certificates/buy",
            method="POST",
            body={"user_id": SPENDER, "amount_uah": 100, "use_gift_balance": True, "payment_method": "card"},
            user=SPENDER,
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("не можна купити", payload.get("error") or "")
        self.assertEqual(self.gifts.get_balance(SPENDER), 150)
        status, payload = self.req("/api/gift-withdraw", method="POST", body={"user_id": SPENDER}, user=SPENDER)
        self.assertIn(status, (401, 403, 404, 405))

    def test_full_and_partial_payment(self):
        self.main.db_exec(
            "INSERT OR REPLACE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
            (SPENDER, 40, "2026-12-28 12:00:00"),
        )
        status, full = self.req(
            "/api/submit-order",
            method="POST",
            body={
                "user_id": SPENDER,
                "username": "spender",
                "pack": PACK_40,
                "player_id": PLAYER_ID,
                "player_nick": "Gift",
                "amount": 40,
                "use_gift_balance": True,
            },
            user=SPENDER,
        )
        self.assertEqual(status, 200, full)
        self.assertTrue(full.get("ok"), full)
        self.assertTrue(full.get("fully_covered_by_gift"), full)
        self.assertEqual(float(full.get("final_price") or 0), 0)
        self.assertEqual(self.gifts.get_balance(SPENDER), 0)
        row = self.main.db_query_one(
            "SELECT payment_method, gift_paid_uah, status FROM orders WHERE id=?",
            (full["order_id"],),
        )
        self.assertEqual(row[0], "gift")
        self.assertEqual(float(row[1] or 0), 40)
        self.assertEqual(row[2], "pending")

        self.main.db_exec(
            "INSERT OR REPLACE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
            (SPENDER, 15, "2026-12-28 12:00:00"),
        )
        status, partial = self.req(
            "/api/submit-order",
            method="POST",
            body={
                "user_id": SPENDER,
                "username": "spender",
                "pack": PACK_40,
                "player_id": PLAYER_ID,
                "player_nick": "Gift",
                "amount": 40,
                "use_gift_balance": True,
            },
            user=SPENDER,
        )
        self.assertEqual(status, 200, partial)
        self.assertTrue(partial.get("ok"), partial)
        self.assertFalse(partial.get("fully_covered_by_gift"))
        self.assertEqual(float(partial.get("gift_paid_uah") or 0), 15)
        self.assertEqual(float(partial.get("final_price") or 0), 25)
        self.assertEqual(self.gifts.get_balance(SPENDER), 0)

    def test_refund_on_cancel(self):
        self.main.db_exec(
            "INSERT OR REPLACE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
            (SPENDER, 40, "2026-12-28 12:00:00"),
        )
        status, ordered = self.req(
            "/api/submit-order",
            method="POST",
            body={
                "user_id": SPENDER,
                "username": "spender",
                "pack": PACK_40,
                "player_id": PLAYER_ID,
                "amount": 40,
                "use_gift_balance": True,
            },
            user=SPENDER,
        )
        self.assertEqual(status, 200, ordered)
        self.assertEqual(self.gifts.get_balance(SPENDER), 0)
        self.assertTrue(self.main.cancel_order_and_refund(ordered["order_id"]))
        self.assertEqual(self.gifts.get_balance(SPENDER), 40)
        self.assertTrue(self.main.cancel_order_and_refund(ordered["order_id"]) or True)
        self.assertEqual(self.gifts.get_balance(SPENDER), 40)

    def test_idor_and_auth(self):
        issued = self._issue("GIFTIDOR1", BUYER, 100)
        status, mine = self.req(f"/api/gift-certificates?user_id={BUYER}", user=BUYER)
        self.assertEqual(status, 200, mine)
        codes = [c.get("code") for c in mine.get("certificates") or []]
        self.assertIn(issued["code"], codes)
        status, other = self.req(f"/api/gift-certificates?user_id={BUYER}", user=OTHER)
        self.assertIn(status, (401, 403), other)
        status, stolen = self.req(f"/api/gift-certificates?user_id={OTHER}", user=OTHER)
        self.assertEqual(status, 200, stolen)
        other_codes = [c.get("code") for c in stolen.get("certificates") or []]
        self.assertNotIn(issued["code"], other_codes)
        status, anon = self.req("/api/gift-certificates")
        self.assertIn(status, (401, 403), anon)
        status, redeem = self.req(
            "/api/gift-certificates/redeem",
            method="POST",
            body={"user_id": BUYER, "code": issued["code"]},
            user=OTHER,
        )
        self.assertIn(status, (401, 403), redeem)
        self.assertEqual(self.gifts.get_balance(BUYER), 0)

    def test_admin_auth_list_and_disable(self):
        issued = self._issue("GIFTADM1", BUYER, 100)
        status, denied = self.req("/api/admin/gift-certificates")
        self.assertEqual(status, 403, denied)
        status, listed = self.req("/api/admin/gift-certificates", admin=True)
        self.assertEqual(status, 200, listed)
        codes = [c.get("code") for c in listed.get("certificates") or []]
        self.assertIn(issued["code"], codes)
        status, denied_dis = self.req(
            "/api/admin/gift-certificates/disable",
            method="POST",
            body={"code": issued["code"]},
        )
        self.assertEqual(status, 403, denied_dis)
        status, disabled = self.req(
            "/api/admin/gift-certificates/disable",
            method="POST",
            body={"code": issued["code"]},
            admin=True,
        )
        self.assertEqual(status, 200, disabled)
        self.assertTrue(disabled.get("ok"), disabled)
        row = self.main.db_query_one("SELECT status FROM gift_certificates WHERE code=?", (issued["code"],))
        self.assertEqual(row[0], "disabled")

    def test_buy_uses_server_price_and_rejects_forged_amount(self):
        status, bad = self.req(
            "/api/gift-certificates/buy",
            method="POST",
            body={"user_id": BUYER, "amount_uah": 1, "payment_method": "card"},
            user=BUYER,
        )
        self.assertEqual(status, 400, bad)
        status, forged = self.req(
            "/api/gift-certificates/buy",
            method="POST",
            body={"user_id": BUYER, "amount_uah": 100, "amount": 1, "payment_method": "card"},
            user=BUYER,
        )
        self.assertEqual(status, 200, forged)
        row = self.main.db_query_one("SELECT pack, amount FROM orders WHERE id=?", (forged["order_id"],))
        self.assertEqual(row[0], self.gifts.pack_name(100))
        self.assertEqual(float(row[1]), 100)
        status, neg = self.req(
            "/api/submit-order",
            method="POST",
            body={
                "user_id": SPENDER,
                "pack": PACK_40,
                "player_id": PLAYER_ID,
                "amount": 40,
                "use_gift_balance": True,
                "gift_uah": -20,
            },
            user=SPENDER,
        )
        self.assertEqual(status, 409, neg)

    def test_stars_conversion_uses_shop_rate(self):
        rate = self.main.get_effective_stars_rate()
        stars = self.gifts.stars_for_uah(100, rate)
        self.assertEqual(stars, self.gifts.stars_for_uah(100, rate))
        self.assertGreaterEqual(stars, 1)
        self.assertGreaterEqual(stars * rate + 1e-9, 100)

    def test_miniapp_escapes_certificate_output(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("🎁 Сертифікати", html)
        self.assertIn("esc(c.code", html)
        self.assertIn("/api/gift-certificates/redeem", html)
        self.assertIn("agiftcerts", html)

    def test_miniapp_card_buy_reuses_shop_payment_screen(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn('id="shopPay"', html)
        self.assertIn('id="payCardDisplay"', html)
        self.assertIn('id="payBtn"', html)
        self.assertIn('id="verifyPayBtn"', html)
        self.assertIn("/api/payment-cards", html)
        self.assertIn("/api/verify-payment", html)
        buy_fn = html.split("async function buyGiftCert(method)", 1)[1].split("async function redeemGiftCert()", 1)[0]
        self.assertIn("startGiftCertCardPay", buy_fn)
        self.assertNotIn("Оплатіть ' + (r.amount_uah || '') + ' грн карткою", buy_fn)
        start_fn = html.split("function startGiftCertCardPay()", 1)[1].split("async function buyGiftCert(method)", 1)[0]
        self.assertIn("shopPay", start_fn)
        self.assertIn("loadPayCards()", start_fn)
        self.assertIn("payCardDisplay", html)
        submit_fn = html.split("async function submitOrder()", 1)[1].split("async function verifyPaymentFromMiniApp()", 1)[0]
        self.assertIn("_giftCertCardCheckout", submit_fn)
        self.assertIn("/api/gift-certificates/buy", html)
        self.assertIn("paymentPayloadFields()", html)
        verify_fn = html.split("async function verifyPaymentFromMiniApp()", 1)[1].split("function resetShop()", 1)[0]
        self.assertIn("/api/verify-payment", verify_fn)


if __name__ == "__main__":
    unittest.main()


class GiftRefundCompletionTests(unittest.TestCase):
    """Reuses the gift test fixtures without re-running the inherited tests."""
    setUpClass = GiftCertificateTests.__dict__["setUpClass"]
    tearDownClass = GiftCertificateTests.__dict__["tearDownClass"]
    setUp = GiftCertificateTests.setUp
    req = GiftCertificateTests.req
    req_raw = GiftCertificateTests.__dict__["req_raw"]

    def test_admin_completed_refund_returns_held_gift_balance(self):
        import asyncio
        import growth_features as gf

        spender = SPENDER
        self.main.db_exec(
            "INSERT OR REPLACE INTO gift_balances (user_id, balance_uah, updated_at) VALUES (?,?,?)",
            (spender, 100, self.main.created_at_now()),
        )
        self.main.reset_rate_limits()
        status, res = self.req(
            "/api/submit-order", "POST",
            {"pack": PACK_40, "player_id": PLAYER_ID, "amount": 40, "use_gift_balance": True},
            user=spender,
        )
        self.assertTrue(res.get("ok"), res)
        order_id = res["order_id"]
        self.assertAlmostEqual(self.gifts.get_balance(spender), 60.0)
        self.assertTrue(gf.start_refund_request(spender, order_id).get("ok"))
        self.assertTrue(gf.submit_refund_card(spender, "4111111111111111").get("ok"))

        class _User:
            id = 1440236609

        class _Q:
            data = f"refund_done:{order_id}"
            from_user = _User()

            async def answer(self, *a, **kw):
                return None

            async def edit_message_text(self, text, **kw):
                return None

        class _Upd:
            callback_query = _Q()
            effective_user = _User()

        asyncio.run(self.main.callback(_Upd(), None))
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "refunded")
        self.assertAlmostEqual(self.gifts.get_balance(spender), 100.0)
        hold = self.main.db_query_one("SELECT status FROM gift_order_holds WHERE order_id=?", (order_id,))
        self.assertEqual(hold[0], "refunded")
        # second completion is idempotent
        asyncio.run(self.main.callback(_Upd(), None))
        self.assertAlmostEqual(self.gifts.get_balance(spender), 100.0)
