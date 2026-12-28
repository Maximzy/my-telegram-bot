#!/usr/bin/env python3
"""Security hardening regression tests (defensive)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
DATA_DIR = "/tmp/nezuko-t19-security-tests"
UC_A = "60 UC - 40 грн"
UC_B = "325 UC - 195 грн"
HTML = (ROOT / "miniapp.html").read_text(encoding="utf-8")


MAIN = None


def _init_data(user_id, username="buyer", first_name="Buyer"):
    from auth_security import build_telegram_init_data
    token = getattr(MAIN, "TOKEN", None) or BOT_TOKEN
    user = json.dumps({"id": user_id, "first_name": first_name, "username": username}, separators=(",", ":"))
    return build_telegram_init_data({"auth_date": str(int(time.time())), "query_id": "AAEt19", "user": user}, token)


def _http(url, method="GET", body=None, headers=None, raw_body=None):
    data = raw_body if raw_body is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw) if raw else {}
            except Exception:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except Exception:
            return exc.code, {"raw": raw}


class _Q:
    def __init__(self, data, uid):
        self.data = data
        self.from_user = type("U", (), {"id": uid, "username": "u%d" % uid})()
        self.answers = []
        self.edits = []
        self.message = type("M", (), {"chat_id": uid})()

    async def answer(self, text=None, **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


class _Ctx:
    def __init__(self):
        self.bot = _Bot()


class SecurityHardeningTests(unittest.TestCase):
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
        import main
        import payment_service
        import fragment_delivery
        cls.main = main
        global MAIN
        MAIN = main
        cls.ps = payment_service
        cls.fd = fragment_delivery
        cls.sent = []
        main._send_tg_message = lambda chat_id, text, parse_mode=None, reply_markup=None: cls.sent.append((chat_id, text)) or True
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main.PolicyHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        host, port = cls.server.server_address
        cls.base = "http://%s:%s" % (host, port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        m = self.main
        self._saved_admin_pw = m.ADMIN_PASSWORD
        if not m.ADMIN_PASSWORD:
            m.ADMIN_PASSWORD = ADMIN_PASSWORD
        m.reset_rate_limits()
        with m._rl_lock:
            m._rl_admin_fails.clear()
            m._rl_admin_lockout.clear()
            m._rl_admin_global_fails[:] = []
            m._rl_admin_global_lockout["until"] = 0
        type(self).sent = []
        m.db_exec("DELETE FROM orders WHERE id LIKE 'T19%'")
        # Other test modules share the same SQLite DB under `unittest discover`; their leftover
        # pending orders must not make this module's Monobank amounts look ambiguous.
        m.db_exec("UPDATE orders SET status='cancelled' WHERE status='pending'")

    def tearDown(self):
        self.main.ADMIN_PASSWORD = self._saved_admin_pw

    def _order(self, oid, chat_id, amount="40", pack=UC_A, status="pending", mono=None, fc=None):
        self.main.db_exec("DELETE FROM orders WHERE id=?", (oid,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_card_id, payment_bank, monobank_tx_id, fazercards_order_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, "buyer", pack, status, chat_id, "51234567", self.main.created_at_now(), amount, "monobank", "Monobank", mono, fc),
        )

    # ── 1. Monobank ────────────────────────────────────────────────────
    def _fake_statement(self, txs):
        ps = self.ps
        self._orig = (ps.MONOBANK_TOKEN, ps.MONOBANK_ACCOUNT_ID, ps.monobank.get_statement, ps.fazercards.create_topup_order)
        ps.MONOBANK_TOKEN = "test-token"
        ps.MONOBANK_ACCOUNT_ID = "acc"
        ps.monobank.get_statement = lambda from_ts=None, to_ts=None: list(txs)
        self.fc_calls = []

        def fake_fc(**kw):
            self.fc_calls.append(kw)
            return {"id": "fc_%d" % len(self.fc_calls), "status": "processing"}
        ps.fazercards.create_topup_order = fake_fc

    def _restore_statement(self):
        ps = self.ps
        ps.MONOBANK_TOKEN, ps.MONOBANK_ACCOUNT_ID, ps.monobank.get_statement, ps.fazercards.create_topup_order = self._orig

    def test_monobank_tx_reuse_blocked(self):
        self._order("T19MONOA", 555001)
        self._order("T19MONOB", 555002)
        self._fake_statement([{"id": "tx-one", "amount": 4000}])
        try:
            r1 = self.ps.verify_and_deliver("T19MONOA", UC_A, "51234567", 40.0, 555001)
            r2 = self.ps.verify_and_deliver("T19MONOB", UC_A, "51234567", 40.0, 555002)
        finally:
            self._restore_statement()
        self.assertTrue(r1["verified"], r1)
        self.assertEqual(r1["monobank_tx_id"], "tx-one")
        self.assertFalse(r2["verified"], r2)
        self.assertEqual(len(self.fc_calls), 1)
        self.assertEqual(self.main.db_query_one("SELECT monobank_tx_id FROM orders WHERE id='T19MONOA'")[0], "tx-one")
        self.assertFalse(self.main.db_query_one("SELECT monobank_tx_id FROM orders WHERE id='T19MONOB'")[0])

    def test_monobank_same_order_retry_keeps_own_tx(self):
        self._order("T19MONOC", 555003)
        self._fake_statement([{"id": "tx-own", "amount": 4000}])
        try:
            r1 = self.ps.verify_and_deliver("T19MONOC", UC_A, "51234567", 40.0, 555003)
            r2 = self.ps.verify_and_deliver("T19MONOC", UC_A, "51234567", 40.0, 555003)
        finally:
            self._restore_statement()
        self.assertTrue(r1["verified"])
        self.assertTrue(r2["verified"], r2)

    def test_monobank_exact_match_preferred_over_tolerance(self):
        self._order("T19MONOD", 555004)
        self._fake_statement([{"id": "tx-near", "amount": 4050}, {"id": "tx-exact", "amount": 4000}])
        try:
            r = self.ps.verify_and_deliver("T19MONOD", UC_A, "51234567", 40.0, 555004)
        finally:
            self._restore_statement()
        self.assertTrue(r["verified"])
        self.assertEqual(r["monobank_tx_id"], "tx-exact")

    def test_monobank_tolerance_fallback_still_works(self):
        self._order("T19MONOE", 555005)
        self._fake_statement([{"id": "tx-near2", "amount": 3950}])
        try:
            r = self.ps.verify_and_deliver("T19MONOE", UC_A, "51234567", 40.0, 555005)
        finally:
            self._restore_statement()
        self.assertTrue(r["verified"], r)
        self.assertEqual(r["monobank_tx_id"], "tx-near2")

    def test_monobank_concurrent_claim_single_winner(self):
        self._order("T19MONOF", 555006)
        self._order("T19MONOG", 555007)
        results = []
        def run(oid):
            results.append(self.main._claim_monobank_tx(oid, "tx-race"))
        ts = [threading.Thread(target=run, args=(o,)) for o in ("T19MONOF", "T19MONOG")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), [False, True])

    def test_monobank_unique_index_exists(self):
        rows = self.main.db_query("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_orders_monobank_tx_id_unique'")
        self.assertTrue(rows)

    def test_verify_payment_requires_initdata_and_ownership(self):
        self._order("T19VP1", 555010)
        st, p = _http(self.base + "/api/verify-payment", "POST", {"order_id": "T19VP1"})
        self.assertEqual(st, 401, p)
        st, p = _http(self.base + "/api/verify-payment", "POST", {"order_id": "T19VP1"},
                      headers={"X-Telegram-Init-Data": _init_data(555011)})
        self.assertEqual(st, 403, p)
        called = []
        orig = self.main._ps_verify_and_deliver
        self.main._ps_verify_and_deliver = lambda **kw: called.append(kw) or {"verified": False, "message": "stub"}
        try:
            st, p = _http(self.base + "/api/verify-payment", "POST", {"order_id": "T19VP1"},
                          headers={"X-Telegram-Init-Data": _init_data(555010)})
            self.assertEqual(st, 200, p)
            self.assertEqual(len(called), 1)
            st, p = _http(self.base + "/api/verify-payment", "POST", {"order_id": "T19VP1"},
                          headers={"X-Telegram-Init-Data": _init_data(MAIN.MY_ID)})
            self.assertEqual(st, 200, p)
            self.assertEqual(len(called), 2)
        finally:
            self.main._ps_verify_and_deliver = orig

    def test_paid_callback_ownership(self):
        self._order("T19CB1", 555020)
        called = []
        orig = self.main._ps_verify_and_deliver
        self.main._ps_verify_and_deliver = lambda **kw: called.append(kw) or {"verified": False, "message": "stub"}
        try:
            q = _Q("paid_T19CB1", 555021)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
            self.assertEqual(called, [])
            q2 = _Q("paid_T19CB1", 555020)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q2})(), _Ctx()))
            self.assertEqual(len(called), 1)
        finally:
            self.main._ps_verify_and_deliver = orig

    def test_monobank_webhook_does_not_trust_payload_and_dedups(self):
        self._order("T19WH1", 555030)
        self._order("T19WH2", 555031)
        self._fake_statement([])  # real statement has no such payment
        try:
            st, p = _http(self.base + "/webhooks/monobank", "POST",
                          {"data": {"statementItem": {"id": "forged", "amount": 4000}}})
            self.assertEqual(st, 200)
        finally:
            self._restore_statement()
        for oid in ("T19WH1", "T19WH2"):
            row = self.main.db_query_one("SELECT payment_verified, status FROM orders WHERE id=?", (oid,))
            self.assertFalse(row[0], row)
            self.assertEqual(row[1], "pending")
        self._fake_statement([{"id": "tx-wh", "amount": 4000}])
        try:
            for _ in range(2):
                st, p = _http(self.base + "/webhooks/monobank", "POST",
                              {"data": {"statementItem": {"id": "tx-wh", "amount": 4000}}})
                self.assertEqual(st, 200)
        finally:
            self._restore_statement()
        # Round 3 (H2): two different users have active pending orders for 40 UAH, so the
        # webhook must not guess (oldest-first could hand the payment to the wrong buyer).
        rows = self.main.db_query("SELECT id FROM orders WHERE monobank_tx_id='tx-wh'")
        self.assertEqual(len(rows), 0, rows)
        self.assertTrue(any("неоднозначна" in str(t) for _, t in type(self).sent), type(self).sent)
        # With a single unambiguous pending order the same transfer is delivered exactly once.
        self.main.db_exec("UPDATE orders SET status='cancelled' WHERE id='T19WH2'")
        type(self).sent = []
        self._fake_statement([{"id": "tx-wh", "amount": 4000}])
        try:
            for _ in range(2):
                st, p = _http(self.base + "/webhooks/monobank", "POST",
                              {"data": {"statementItem": {"id": "tx-wh", "amount": 4000}}})
                self.assertEqual(st, 200)
        finally:
            self._restore_statement()
        rows = self.main.db_query("SELECT id FROM orders WHERE monobank_tx_id='tx-wh'")
        self.assertEqual([r[0] for r in rows], ["T19WH1"], rows)
        self.assertEqual(len(self.fc_calls), 1)

    # ── 1b. Monobank webhook amount matching (no substring match) ──────
    def _wh_order(self, oid, chat_id, amount, card_id="monobank", bank="Monobank", method=None, created=None):
        m = self.main
        m.db_exec("DELETE FROM orders WHERE id=?", (oid,))
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_card_id, payment_bank, payment_method) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (oid, "buyer", UC_A, "pending", chat_id, "51234567", created or m.created_at_now(), amount, card_id, bank, method),
        )

    def _wh_state(self, oid):
        row = self.main.db_query_one("SELECT payment_verified, status, monobank_tx_id FROM orders WHERE id=?", (oid,))
        return row

    def _wh_post(self, tx_id, kop):
        st, p = _http(self.base + "/webhooks/monobank", "POST", {"data": {"statementItem": {"id": tx_id, "amount": kop}}})
        self.assertEqual(st, 200, p)
        self.assertEqual(p, {"status": "ok"})

    def _wh_cleanup(self):
        self.main.db_exec("DELETE FROM orders WHERE id LIKE 'T22%'")

    def test_monobank_webhook_100_never_confirms_1000_order(self):
        self._wh_cleanup()
        self._wh_order("T22BIG", 556001, "1000", created="2026-01-01 10:00:00")
        self._fake_statement([{"id": "tx-t22-100", "amount": 10000}])
        try:
            self._wh_post("tx-t22-100", 10000)
            big = self._wh_state("T22BIG")
            self.assertFalse(big[0], big)
            self.assertEqual(big[1], "pending")
            self.assertFalse(big[2])
            self.assertEqual(self.fc_calls, [])
            # Now the matching 100 UAH order exists too: it, and only it, gets confirmed.
            self._wh_order("T22SMALL", 556002, "100", created="2026-01-01 11:00:00")
            self._wh_post("tx-t22-100", 10000)
        finally:
            self._restore_statement()
            small = self._wh_state("T22SMALL")
            big = self._wh_state("T22BIG")
            self._wh_cleanup()
        self.assertTrue(small[0], small)
        self.assertEqual(small[2], "tx-t22-100")
        self.assertFalse(big[0], big)
        self.assertEqual(big[1], "pending")

    def test_monobank_webhook_passes_order_stored_amount(self):
        self._wh_cleanup()
        self._wh_order("T22PASS", 556003, "100,50 грн")
        seen = []
        orig = self.main._ps_verify_and_deliver
        self.main._ps_verify_and_deliver = lambda **kw: seen.append(kw) or {"verified": False}
        try:
            self._wh_post("tx-t22-pass", 10000)  # webhook says 100.00, order stored 100.50 -> within ±1
        finally:
            self.main._ps_verify_and_deliver = orig
            self._wh_cleanup()
        self.assertEqual(len(seen), 1, seen)
        self.assertAlmostEqual(seen[0]["amount_uah"], 100.5)

    def test_monobank_webhook_exact_and_tolerance_still_work(self):
        self._wh_cleanup()
        try:
            self._wh_order("T22EX", 556004, "250")
            self._fake_statement([{"id": "tx-t22-ex", "amount": 25000}])
            try:
                self._wh_post("tx-t22-ex", 25000)
            finally:
                self._restore_statement()
            self.assertEqual(self._wh_state("T22EX")[2], "tx-t22-ex")

            # ±1 UAH: customer paid 99.50 for a 100 UAH order
            self._wh_order("T22TOL", 556005, "100")
            self._fake_statement([{"id": "tx-t22-tol", "amount": 9950}])
            try:
                self._wh_post("tx-t22-tol", 9950)
            finally:
                self._restore_statement()
            self.assertEqual(self._wh_state("T22TOL")[2], "tx-t22-tol")

            # stored as float-like text "100.0"
            self._wh_order("T22FLT", 556006, "100.0")
            self._fake_statement([{"id": "tx-t22-flt", "amount": 10000}])
            try:
                self._wh_post("tx-t22-flt", 10000)
            finally:
                self._restore_statement()
            self.assertEqual(self._wh_state("T22FLT")[2], "tx-t22-flt")
        finally:
            self._wh_cleanup()

    def test_monobank_webhook_exact_preferred_over_near(self):
        self._wh_cleanup()
        self._wh_order("T22NEAR", 556007, "100.60", created="2026-01-01 09:00:00")
        self._wh_order("T22EXACT", 556008, "100", created="2026-01-01 12:00:00")
        self._fake_statement([{"id": "tx-t22-pref", "amount": 10000}])
        try:
            self._wh_post("tx-t22-pref", 10000)
        finally:
            self._restore_statement()
            near = self._wh_state("T22NEAR")
            exact = self._wh_state("T22EXACT")
            self._wh_cleanup()
        self.assertEqual(exact[2], "tx-t22-pref", exact)
        self.assertFalse(near[0], near)

    def test_monobank_webhook_ignores_non_monobank_orders(self):
        self._wh_cleanup()
        self._wh_order("T22CARD", 556009, "300", card_id="privat_1", bank="ПриватБанк")
        self._wh_order("T22CRYPTO", 556010, "300", card_id="crypto_usdt_ton", bank="USDT (TON)", method="crypto_usdt_ton")
        self._wh_order("T22REF", 556011, "300", card_id="referral", bank="Реферальний баланс")
        self._wh_order("T22BANKONLY", 556012, "300", card_id=None, bank="A-Bank")
        self._fake_statement([{"id": "tx-t22-nm", "amount": 30000}])
        try:
            self._wh_post("tx-t22-nm", 30000)
            states = {o: self._wh_state(o) for o in ("T22CARD", "T22CRYPTO", "T22REF", "T22BANKONLY")}
            self.assertEqual(self.fc_calls, [])
            self._wh_order("T22MONO", 556013, "300")
            self._wh_post("tx-t22-nm", 30000)
            mono = self._wh_state("T22MONO")
            states_after = {o: self._wh_state(o) for o in states}
        finally:
            self._restore_statement()
            self._wh_cleanup()
        for o, s in states.items():
            self.assertFalse(s[0], (o, s))
            self.assertEqual(s[1], "pending", (o, s))
        for o, s in states_after.items():
            self.assertFalse(s[0], (o, s))
        self.assertEqual(mono[2], "tx-t22-nm", mono)

    def test_monobank_amount_parser_and_selector_units(self):
        m = self.main
        self.assertEqual(m._parse_order_amount_uah("100"), 100.0)
        self.assertEqual(m._parse_order_amount_uah("100 грн"), 100.0)
        self.assertEqual(m._parse_order_amount_uah("100.0"), 100.0)
        self.assertEqual(m._parse_order_amount_uah("100,50"), 100.5)
        self.assertEqual(m._parse_order_amount_uah(1000), 1000.0)
        self.assertIsNone(m._parse_order_amount_uah(""))
        self.assertIsNone(m._parse_order_amount_uah(None))
        rows = [
            ("A", "p", "1", 1, "1000", "monobank", "Monobank", None),
            ("B", "p", "1", 1, "100", "monobank", "Monobank", None),
            ("C", "p", "1", 1, "100", "privat", "ПриватБанк", None),
        ]
        self.assertEqual([c[0] for c in m._select_monobank_webhook_candidates(rows, 100.0)], ["B"])
        self.assertEqual([c[0] for c in m._select_monobank_webhook_candidates(rows, 1000.0)], ["A"])

    # ── 2. mix pack name ───────────────────────────────────────────────
    def test_mix_pack_name_spoof_blocked(self):
        import shop_plus
        uid = 555040
        quote = shop_plus.quote_pubg_order(uid, [UC_A, UC_B], 0, apply_vip=False)
        price = int(quote["final_price"])
        st, p = _http(self.base + "/api/submit-order", "POST", {
            "user_id": uid, "username": "buyer", "pack": "⭐ 50000 Зірок",
            "player_id": "51234567", "amount": price, "mix_packs": [UC_A, UC_B],
            "payment_card_id": "monobank", "payment_bank": "Monobank",
        }, headers={"X-Telegram-Init-Data": _init_data(uid)})
        self.assertEqual(st, 200, p)
        self.assertTrue(p.get("ok"), p)
        saved = self.main.db_query_one("SELECT pack FROM orders WHERE id=?", (p["order_id"],))[0]
        self.assertEqual(saved, "🎮 Мікс UC: 60 UC + 325 UC (385 UC)")
        self.assertIsNone(self.fd.classify_pack(saved))
        self.assertIsNone(self.ps.get_offer_id_for_pack(saved))

    # ── 3. FazerCards webhook ──────────────────────────────────────────
    def test_fazercards_fail_closed_without_secret(self):
        orig = self.ps.FAZERCARDS_WEBHOOK_SECRET
        self.ps.FAZERCARDS_WEBHOOK_SECRET = ""
        try:
            self._order("T19FC1", 555050, status="processing", fc="fcorder1")
            st, p = _http(self.base + "/webhooks/fazercards", "POST",
                          {"data": {"order_id": "fcorder1", "status": "completed"}})
            self.assertEqual(st, 403, p)
            self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='T19FC1'")[0], "processing")
            self.assertFalse(self.ps.verify_fazercards_webhook(b"{}", "", ""))
        finally:
            self.ps.FAZERCARDS_WEBHOOK_SECRET = orig

    def test_fazercards_signed_exact_match(self):
        orig = self.ps.FAZERCARDS_WEBHOOK_SECRET
        self.ps.FAZERCARDS_WEBHOOK_SECRET = "fc-secret"
        try:
            self._order("T19FC2", 555051, status="processing", fc="abc123")
            self._order("T19FC3", 555052, status="processing", fc="abc123XYZ")
            body = json.dumps({"data": {"order_id": "abc123", "status": "completed"}}).encode()
            sig = "sha256=" + hmac.new(b"fc-secret", body, hashlib.sha256).hexdigest()
            st, p = _http(self.base + "/webhooks/fazercards", "POST", raw_body=body,
                          headers={"X-Webhook-Signature": "bad"})
            self.assertEqual(st, 401)
            st, p = _http(self.base + "/webhooks/fazercards", "POST", raw_body=body,
                          headers={"X-Webhook-Signature": sig})
            self.assertEqual(st, 200, p)
            self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='T19FC2'")[0], "done")
            self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='T19FC3'")[0], "processing")
            # partial id must not match
            body2 = json.dumps({"data": {"order_id": "XYZ", "status": "failed"}}).encode()
            sig2 = hmac.new(b"fc-secret", body2, hashlib.sha256).hexdigest()
            _http(self.base + "/webhooks/fazercards", "POST", raw_body=body2, headers={"X-Webhook-Signature": sig2})
            self.assertEqual(self.main.db_query_one("SELECT status FROM orders WHERE id='T19FC3'")[0], "processing")
        finally:
            self.ps.FAZERCARDS_WEBHOOK_SECRET = orig

    # ── 4. XSS ─────────────────────────────────────────────────────────
    def test_xss_escaping_in_miniapp(self):
        self.assertIn(D + "{esc(t.category)}", HTML)
        self.assertIn(D + "{esc(t.user)}", HTML)
        self.assertIn(D + "{esc((t.message||'').substring(0,80))}", HTML)
        self.assertIn(D + "{esc(ticket.message)}", HTML)
        self.assertNotIn("#" + D + "{t.id} " + D + "{t.category}", HTML)
        self.assertNotIn('ellipsis">' + D + "{ticket.message}</div>", HTML)
        self.assertIn("escMultiline(r.message)", HTML)
        self.assertNotIn("resultDiv.innerHTML = r.message ||", HTML)
        self.assertIn("var serviceVisibility = {};", HTML)
        self.assertIn("_cachedPricesLoaded", HTML)

    # ── 5. admin lockout + IP ──────────────────────────────────────────
    def test_admin_password_lockout(self):
        hdr = {"X-Forwarded-For": "203.0.113.9"}
        codes = []
        for _ in range(5):
            st, p = _http(self.base + "/api/admin/auth", "POST", {"password": "wrong"}, headers=hdr)
            codes.append(st)
        self.assertEqual(codes[:4], [403] * 4, codes)
        self.assertEqual(codes[4], 429, codes)
        st, p = _http(self.base + "/api/admin/auth", "POST", {"password": ADMIN_PASSWORD}, headers=hdr)
        self.assertEqual(st, 429, p)
        self.assertTrue(any("Безпека" in t for _, t in self.sent))
        self.assertFalse(any("wrong" in str(t) for _, t in self.sent))
        # owner initData auto-login still works during lockout
        st, p = _http(self.base + "/api/admin/auth", "POST", {}, headers={**hdr, "X-Telegram-Init-Data": _init_data(MAIN.MY_ID)})
        self.assertEqual(st, 200, p)
        self.assertTrue(p.get("token"))
        # other IP unaffected by per-IP lock, success resets
        st, p = _http(self.base + "/api/admin/auth", "POST", {"password": ADMIN_PASSWORD}, headers={"X-Forwarded-For": "203.0.113.10"})
        self.assertEqual(st, 200, p)

    def test_admin_global_lockout(self):
        for i in range(10):
            _http(self.base + "/api/admin/auth", "POST", {"password": "wrong"}, headers={"X-Forwarded-For": "198.51.100.%d" % (i + 1)})
        st, p = _http(self.base + "/api/admin/auth", "POST", {"password": ADMIN_PASSWORD}, headers={"X-Forwarded-For": "198.51.100.200"})
        self.assertEqual(st, 429, p)

    def test_client_ip_prefers_rightmost_public(self):
        H = type("H", (), {})
        h = H()
        h.headers = {"X-Forwarded-For": "1.2.3.4, 8.8.8.8, 10.0.0.1"}
        h.client_address = ("127.0.0.1", 1)
        self.assertEqual(self.main._get_client_ip(h), "8.8.8.8")
        h.headers = {"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "9.9.9.9"}
        self.assertEqual(self.main._get_client_ip(h), "9.9.9.9")

    def test_removed_admin_session_revoked(self):
        m = self.main
        m.db_exec("INSERT OR IGNORE INTO admins (id) VALUES (?)", (555060,))
        tok = m._issue_admin_session(555060)
        st, p = _http(self.base + "/api/admin/stats", headers={"X-Admin-Token": tok})
        self.assertEqual(st, 200, p)
        m.db_exec("DELETE FROM admins WHERE id=?", (555060,))
        st, p = _http(self.base + "/api/admin/stats", headers={"X-Admin-Token": tok})
        self.assertEqual(st, 403, p)

    # ── 6. atomic bonuses ──────────────────────────────────────────────
    def test_atomic_bonus_double_claim_blocked(self):
        m = self.main
        uid = 555070
        m.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (uid,))
        m.db_exec("INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,?,?)",
                  (uid, "free_uc_60", 60, 0, m.created_at_now()))
        m.db_exec("DELETE FROM orders WHERE chat_id=?", (uid,))
        orig = m._rl_allow
        m._rl_allow = lambda *a, **k: True
        results = []
        def run():
            results.append(_http(self.base + "/api/claim-free-uc", "POST",
                                 {"user_id": uid, "player_id": "51234567", "bonus_type": "free_uc_60"},
                                 headers={"X-Telegram-Init-Data": _init_data(uid)}))
        try:
            ts = [threading.Thread(target=run) for _ in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        finally:
            m._rl_allow = orig
        n = m.db_query_one("SELECT COUNT(*) FROM orders WHERE chat_id=? AND payment='bonus'", (uid,))[0]
        self.assertEqual(n, 1, results)

    def test_atomic_stars_claim_source(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(src.count("UPDATE user_bonuses SET used=1 WHERE id=? AND used=0"), 4)
        self.assertNotIn('db_exec("UPDATE user_bonuses SET used=1 WHERE id=?", (bonus_id,))', src)

    # ── 7. Fragment caps ───────────────────────────────────────────────
    def test_fragment_default_caps_and_daily(self):
        fd = self.fd
        keys = ["FRAGMENT_MAX_ORDER_STARS", "FRAGMENT_MAX_ORDER_TON", "FRAGMENT_DAILY_MAX_TON", "FRAGMENT_DAILY_MAX_STARS"]
        saved = {k: os.environ.get(k) for k in keys}
        for k in keys:
            os.environ.pop(k, None)
        try:
            self.assertEqual(fd.max_order_stars(), 10000)
            self.assertEqual(fd.max_order_ton(), 50.0)
            self.assertEqual(fd.daily_max_ton(), 200.0)
            self.assertEqual(fd.daily_max_stars(), 50000)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_fragment_daily_stars_cap_falls_back_to_manual(self):
        fd = self.fd
        m = self.main
        saved = {k: os.environ.get(k) for k in ["FRAGMENT_WALLET_SEED", "FRAGMENT_AUTO_DELIVERY_ENABLED", "FRAGMENT_DAILY_MAX_STARS"]}
        os.environ["FRAGMENT_DAILY_MAX_STARS"] = "150"
        m.db_exec("DELETE FROM fragment_deliveries")
        now = m.created_at_now()
        m.db_exec("INSERT INTO fragment_deliveries (order_id, kind, recipient, quantity, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                  ("T19FDPREV", "stars", "someone", 100, "delivered", now, now))
        m.db_exec("DELETE FROM orders WHERE id='T19FDNEW'")
        m.db_exec("INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
                  ("T19FDNEW", "buyer", "⭐ 100 Зірок", "pending", 555080, "someuser", now, "80"))
        alerts = []
        fd.configure(notify_admin=lambda t: alerts.append(t), notify_buyer=lambda c, i: None)
        orig_enabled = fd.is_enabled
        orig_conf = fd.is_configured
        fd.is_enabled = lambda: True
        fd.is_configured = lambda: True
        try:
            res = fd.deliver_order("T19FDNEW")
        finally:
            fd.is_enabled = orig_enabled
            fd.is_configured = orig_conf
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(res["status"], "manual", res)
        self.assertIn("денний ліміт", res["reason"])
        self.assertTrue(alerts)
        self.assertEqual(m.db_query_one("SELECT status FROM orders WHERE id='T19FDNEW'")[0], "pending")

    # ── 8. cleanups ────────────────────────────────────────────────────
    def test_public_profile_hides_spend_when_unauthenticated(self):
        st, p = _http(self.base + "/api/public-profile?user_id=%d" % MAIN.MY_ID)
        self.assertEqual(st, 200, p)
        self.assertTrue(p.get("ok"))
        self.assertNotIn("total_spent", p)
        self.assertNotIn("total_orders", p)
        st, p = _http(self.base + "/api/public-profile?user_id=%d" % MAIN.MY_ID,
                      headers={"X-Telegram-Init-Data": _init_data(555090)})
        self.assertEqual(st, 200, p)
        self.assertIn("total_spent", p)

    def test_review_username_from_initdata(self):
        uid = 555091
        self.main.db_exec("DELETE FROM reviews WHERE text=?", ("t19 review text",))
        st, p = _http(self.base + "/api/submit-review", "POST",
                      {"user_id": uid, "username": "OWNER_SPOOF", "text": "t19 review text"},
                      headers={"X-Telegram-Init-Data": _init_data(uid, username="realname")})
        self.assertEqual(st, 200, p)
        row = self.main.db_query_one("SELECT user FROM reviews WHERE text=?", ("t19 review text",))
        self.assertEqual(row[0], "@realname")

    def test_wheel_uses_secrets(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        fn = src.split("def spin_wheel_random", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("secrets.SystemRandom()", fn)
        prize = self.main.spin_wheel_random([{"weight": 1, "id": "a"}, {"weight": 1, "id": "b"}])
        self.assertIn(prize["id"], ("a", "b"))

    def test_successful_payment_idempotent_and_amount_checked(self):
        m = self.main
        uid = 555092
        m.db_exec("DELETE FROM user_points WHERE user_id=?", (uid,))

        def make(amount, charge):
            pay = type("P", (), {"invoice_payload": "stars_points_stars_50_%d" % uid, "total_amount": amount,
                                 "currency": "XTR", "telegram_payment_charge_id": charge})()
            user = type("U", (), {"id": uid, "username": "payer"})()
            msg = type("M", (), {"successful_payment": pay, "reply_text": None})()
            async def reply_text(*a, **k):
                return None
            msg.reply_text = reply_text
            return type("Upd", (), {"message": msg, "effective_user": user})()

        asyncio.run(m.successful_payment_handler(make(1, "ch-bad-" + uuid.uuid4().hex), _Ctx()))
        row = m.db_query_one("SELECT points FROM user_points WHERE user_id=?", (uid,))
        self.assertFalse(row and row[0])
        same_charge = "ch-ok-" + uuid.uuid4().hex
        asyncio.run(m.successful_payment_handler(make(50, same_charge), _Ctx()))
        asyncio.run(m.successful_payment_handler(make(50, same_charge), _Ctx()))
        row = m.db_query_one("SELECT points FROM user_points WHERE user_id=?", (uid,))
        self.assertEqual(row[0], 500)



    # ── Round 3: Monobank edge cases (H1, H2, M1, L1) ───────────────────
    def _r3_cleanup(self):
        self.main.db_exec("DELETE FROM orders WHERE id LIKE 'T24%'")

    def _r3_order(self, oid, chat_id, amount, card_id="monobank", bank="Monobank", method=None,
                  payment=None, created=None, status="pending"):
        m = self.main
        m.db_exec("DELETE FROM orders WHERE id=?", (oid,))
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_card_id, payment_bank, payment_method, payment) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, "buyer", UC_A, status, chat_id, "51234567", created or m.created_at_now(), amount,
             card_id, bank, method, payment),
        )

    def _r3_ago(self, minutes):
        from datetime import datetime, timedelta
        return (datetime.now() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")

    def _r3_verify(self, oid, uid):
        return _http(self.base + "/api/verify-payment", "POST", {"order_id": oid},
                     headers={"X-Telegram-Init-Data": _init_data(uid)})

    def _r3_admin_alerts(self):
        return [t for cid, t in type(self).sent if "неоднозначна" in str(t)]

    def test_r3_h1_find_matching_payments_rejects_zero_amount(self):
        ps = self.ps
        stmts = [{"id": "tx-kop", "amount": 1}, {"id": "tx-uah", "amount": 100}, {"id": "tx-zero", "amount": 0}]
        self.assertEqual(ps.monobank.find_matching_payments(stmts, 0), [])
        self.assertEqual(ps.monobank.find_matching_payments(stmts, -100), [])
        self.assertEqual(ps.monobank.find_matching_payments([{"id": "tx-zero", "amount": 0}], 0), [])
        # Normal matching unchanged.
        self.assertEqual([t["id"] for t in ps.monobank.find_matching_payments(stmts, 100)], ["tx-uah"])

    def test_r3_h1_bonus_zero_order_not_auto_verified(self):
        self._r3_cleanup()
        uid = 557001
        self._r3_order("T24BONUS", uid, "0", card_id=None, bank=None, payment="bonus")
        self._r3_order("T24ZERO", uid, 0)
        self._fake_statement([{"id": "tx-r3-kop", "amount": 1}])
        called = []
        orig = self.main._ps_verify_and_deliver
        self.main._ps_verify_and_deliver = lambda **kw: called.append(kw) or orig(**kw)
        try:
            for oid in ("T24BONUS", "T24ZERO"):
                st, p = self._r3_verify(oid, uid)
                self.assertEqual(st, 200, p)
                self.assertFalse(p.get("verified"), p)
                q = _Q("paid_" + oid, uid)
                asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
            states = {o: self._wh_state(o) for o in ("T24BONUS", "T24ZERO")}
            # Webhook with a 1 kop transfer must not pick the bonus order either.
            self._wh_post("tx-r3-kop", 1)
            states_wh = {o: self._wh_state(o) for o in ("T24BONUS", "T24ZERO")}
        finally:
            self.main._ps_verify_and_deliver = orig
            self._restore_statement()
            self._r3_cleanup()
        self.assertEqual(called, [])
        for o, srow in list(states.items()) + list(states_wh.items()):
            self.assertFalse(srow[0], (o, srow))
            self.assertEqual(srow[1], "pending", (o, srow))
        self.assertEqual(self.fc_calls, [])

    def test_r3_h2_webhook_single_match_delivers(self):
        self._r3_cleanup()
        self._r3_order("T24SOLO", 557010, "431")
        self._fake_statement([{"id": "tx-r3-solo", "amount": 43100}])
        try:
            self._wh_post("tx-r3-solo", 43100)
        finally:
            self._restore_statement()
            st = self._wh_state("T24SOLO")
            fc = list(self.fc_calls)
            self._r3_cleanup()
        self.assertEqual(st[2], "tx-r3-solo", st)
        self.assertEqual(len(fc), 1)

    def test_r3_h2_webhook_holds_two_users_same_amount(self):
        self._r3_cleanup()
        self._r3_order("T24ATK", 557020, "433", created=self._r3_ago(10))
        self._r3_order("T24BUY", 557021, "433", created=self._r3_ago(2))
        self._fake_statement([{"id": "tx-r3-amb", "amount": 43300}])
        type(self).sent = []
        try:
            self._wh_post("tx-r3-amb", 43300)
        finally:
            self._restore_statement()
            a, b = self._wh_state("T24ATK"), self._wh_state("T24BUY")
            alerts = self._r3_admin_alerts()
            fc = list(self.fc_calls)
            self._r3_cleanup()
        for st in (a, b):
            self.assertFalse(st[0], st)
            self.assertEqual(st[1], "pending", st)
            self.assertFalse(st[2], st)
        self.assertEqual(fc, [])
        self.assertTrue(alerts, "admin must be alerted")
        self.assertIn("T24ATK", alerts[0])
        self.assertIn("T24BUY", alerts[0])
        self.assertIn("433.00", alerts[0])

    def test_r3_h2_webhook_holds_near_amount_duplicates(self):
        self._r3_cleanup()
        self._r3_order("T24NA", 557022, "436.50")
        self._r3_order("T24NB", 557023, "435.40")
        self._fake_statement([{"id": "tx-r3-near", "amount": 43600}])
        try:
            self._wh_post("tx-r3-near", 43600)
        finally:
            self._restore_statement()
            a, b = self._wh_state("T24NA"), self._wh_state("T24NB")
            self._r3_cleanup()
        self.assertFalse(a[2], a)
        self.assertFalse(b[2], b)

    def test_r3_h2_webhook_holds_when_other_pending_order_is_old(self):
        # Round 4: an old pending order still competes; age must not let the fresh one take the payment.
        self._r3_cleanup()
        self._r3_order("T24OLD", 557030, "437", created=self._r3_ago(5 * 60))
        self._r3_order("T24NEW", 557031, "437", created=self._r3_ago(3))
        self._fake_statement([{"id": "tx-r3-stale", "amount": 43700}])
        type(self).sent = []
        try:
            self._wh_post("tx-r3-stale", 43700)
        finally:
            self._restore_statement()
            old, new = self._wh_state("T24OLD"), self._wh_state("T24NEW")
            alerts = self._r3_admin_alerts()
            fc = list(self.fc_calls)
            self._r3_cleanup()
        for st in (old, new):
            self.assertFalse(st[0], st)
            self.assertEqual(st[1], "pending", st)
            self.assertFalse(st[2], st)
        self.assertEqual(fc, [])
        self.assertTrue(alerts, "admin must be alerted")

    def test_r3_h2_webhook_single_late_order_still_delivers(self):
        self._r3_cleanup()
        self._r3_order("T24LATE", 557032, "439", created=self._r3_ago(3 * 60))
        self._fake_statement([{"id": "tx-r3-late", "amount": 43900}])
        try:
            self._wh_post("tx-r3-late", 43900)
        finally:
            self._restore_statement()
            st = self._wh_state("T24LATE")
            self._r3_cleanup()
        self.assertEqual(st[2], "tx-r3-late", st)

    def test_r3_h2_verify_payment_single_and_collision(self):
        self._r3_cleanup()
        self._r3_order("T24VP1", 557040, "441")
        self._fake_statement([{"id": "tx-r3-vp1", "amount": 44100}])
        try:
            st, p = self._r3_verify("T24VP1", 557040)
        finally:
            self._restore_statement()
        self.assertEqual(st, 200, p)
        self.assertTrue(p.get("verified"), p)
        self.assertEqual(self._wh_state("T24VP1")[2], "tx-r3-vp1")

        self._r3_order("T24VPATK", 557041, "443", created=self._r3_ago(8))
        self._r3_order("T24VPBUY", 557042, "443.50", created=self._r3_ago(1))
        self._fake_statement([{"id": "tx-r3-vp2", "amount": 44350}])
        type(self).sent = []
        try:
            st, p = self._r3_verify("T24VPATK", 557041)
        finally:
            self._restore_statement()
            a, b = self._wh_state("T24VPATK"), self._wh_state("T24VPBUY")
            alerts = self._r3_admin_alerts()
            self._r3_cleanup()
        self.assertEqual(st, 200, p)
        self.assertFalse(p.get("verified"), p)
        self.assertTrue(p.get("manual_review"), p)
        self.assertIn("адміну", p.get("message", ""))
        self.assertFalse(a[0], a)
        self.assertFalse(b[0], b)
        self.assertTrue(alerts)
        self.assertIn("T24VPATK", alerts[0])
        self.assertIn("T24VPBUY", alerts[0])

    def test_r3_h2_verify_payment_old_other_user_still_blocks(self):
        # Round 4: another user's old pending order still makes the amount ambiguous.
        self._r3_cleanup()
        self._r3_order("T24VOLD", 557050, "445", created=self._r3_ago(6 * 60))
        self._r3_order("T24VNEW", 557051, "445", created=self._r3_ago(1))
        self._fake_statement([{"id": "tx-r3-vp3", "amount": 44500}])
        try:
            st, p = self._r3_verify("T24VNEW", 557051)
        finally:
            self._restore_statement()
            new = self._wh_state("T24VNEW")
            self._r3_cleanup()
        self.assertEqual(st, 200, p)
        self.assertFalse(p.get("verified"), p)
        self.assertTrue(p.get("manual_review"), p)
        self.assertFalse(new[0], new)
        self.assertEqual(new[1], "pending", new)
        self.assertFalse(new[2], new)

    def test_r3_h2_paid_callback_collision_holds(self):
        self._r3_cleanup()
        self._r3_order("T24PA", 557060, "447")
        self._r3_order("T24PB", 557061, "447")
        self._fake_statement([{"id": "tx-r3-paid", "amount": 44700}])
        type(self).sent = []
        try:
            q = _Q("paid_T24PA", 557060)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
        finally:
            self._restore_statement()
            a = self._wh_state("T24PA")
            alerts = self._r3_admin_alerts()
            self._r3_cleanup()
        self.assertFalse(a[0], a)
        self.assertEqual(a[1], "pending", a)
        self.assertTrue(any("ручну перевірку" in str(t) for t in q.edits), q.edits)
        self.assertTrue(alerts)

    def test_r3_m1_paid_callback_rejects_non_monobank(self):
        self._r3_cleanup()
        cases = {
            "T24MCARD": dict(card_id="privat_1", bank="ПриватБанк"),
            "T24MCRYPTO": dict(card_id="crypto_usdt_ton", bank="USDT (TON)", method="crypto_usdt_ton"),
            "T24MREF": dict(card_id="referral", bank="Реферальний баланс", method="referral"),
            "T24MBONUS": dict(card_id=None, bank=None, payment="bonus"),
        }
        called = []
        orig = self.main._ps_verify_and_deliver
        self.main._ps_verify_and_deliver = lambda **kw: called.append(kw) or {"verified": False, "message": "stub"}
        edits = {}
        try:
            for i, (oid, kw) in enumerate(cases.items()):
                uid = 557070 + i
                self._r3_order(oid, uid, "40" if oid != "T24MBONUS" else "0", **kw)
                q = _Q("paid_" + oid, uid)
                asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
                edits[oid] = list(q.edits)
            # A normal Monobank order from the Telegram bot (payment='card') still gets checked.
            self._r3_order("T24MMONO", 557080, "40", card_id=None, bank=None, payment="card")
            q = _Q("paid_T24MMONO", 557080)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
        finally:
            self.main._ps_verify_and_deliver = orig
            self._r3_cleanup()
        self.assertEqual([c["order_id"] for c in called], ["T24MMONO"], called)
        for oid, e in edits.items():
            self.assertTrue(any("не оплачується через Monobank" in str(t) or "без оплати" in str(t) for t in e), (oid, e))

    def test_r3_l1_donate_confirmed_requires_owner(self):
        m = self.main
        owner, stranger = 557090, 557091
        don_id = m.db_exec(
            "INSERT INTO donations (user_id, username, amount, method, status, created_at) VALUES (?,?,?,?,?,?)",
            (owner, "donor", 100, "card", "pending", m.created_at_now()),
        ).lastrowid
        ctx = _Ctx()
        q = _Q(f"donate_confirmed_{don_id}", stranger)
        asyncio.run(m.callback(type("Upd", (), {"callback_query": q})(), ctx))
        status_after_stranger = m.db_query_one("SELECT status FROM donations WHERE id=?", (don_id,))[0]
        sent_after_stranger = list(ctx.bot.sent)
        q2 = _Q(f"donate_confirmed_{don_id}", owner)
        asyncio.run(m.callback(type("Upd", (), {"callback_query": q2})(), ctx))
        status_after_owner = m.db_query_one("SELECT status FROM donations WHERE id=?", (don_id,))[0]
        m.db_exec("DELETE FROM donations WHERE id=?", (don_id,))
        self.assertEqual(status_after_stranger, "pending")
        self.assertEqual(sent_after_stranger, [])
        self.assertTrue(q.answers)
        self.assertEqual(status_after_owner, "unverified")
        self.assertTrue(any(cid == m.MY_ID for cid, _ in ctx.bot.sent))


    # ── Round 4: the 30-minute age bypass must not exist on any path ─────
    def _r4_assert_held(self, *oids):
        for oid in oids:
            st = self._wh_state(oid)
            self.assertFalse(st[0], (oid, st))
            self.assertEqual(st[1], "pending", (oid, st))
            self.assertFalse(st[2], (oid, st))

    def test_r4_webhook_old_victim_blocks_fresh_attacker(self):
        self._r3_cleanup()
        self._r3_order("T24R4WVIC", 558001, "451", created=self._r3_ago(45))
        self._r3_order("T24R4WATK", 558002, "451", created=self._r3_ago(2))
        self._fake_statement([{"id": "tx-r4-wh", "amount": 45100}])
        type(self).sent = []
        try:
            self._wh_post("tx-r4-wh", 45100)
            vic, atk = self._wh_state("T24R4WVIC"), self._wh_state("T24R4WATK")
            alerts = self._r3_admin_alerts()
            fc_held = list(self.fc_calls)
            self._r4_assert_held("T24R4WVIC", "T24R4WATK")
            # Control: the old order is cancelled, so only one pending order remains.
            self.main.db_exec("UPDATE orders SET status='canceled' WHERE id='T24R4WVIC'")
            self._wh_post("tx-r4-wh", 45100)
            atk_after = self._wh_state("T24R4WATK")
            fc_after = list(self.fc_calls)
        finally:
            self._restore_statement()
            self._r3_cleanup()
        for st in (vic, atk):
            self.assertFalse(st[0], st)
            self.assertEqual(st[1], "pending", st)
            self.assertFalse(st[2], st)
        self.assertEqual(fc_held, [])
        self.assertTrue(alerts, "admin must be alerted")
        self.assertIn("T24R4WVIC", alerts[0])
        self.assertIn("T24R4WATK", alerts[0])
        self.assertEqual(atk_after[2], "tx-r4-wh", atk_after)
        self.assertEqual(len(fc_after), 1, fc_after)

    def test_r4_verify_payment_old_victim_blocks_fresh_attacker(self):
        self._r3_cleanup()
        self._r3_order("T24R4VVIC", 558011, "453", created=self._r3_ago(45))
        self._r3_order("T24R4VATK", 558012, "453", created=self._r3_ago(2))
        self._fake_statement([{"id": "tx-r4-vp", "amount": 45300}])
        type(self).sent = []
        try:
            st, p = self._r3_verify("T24R4VATK", 558012)
            atk = self._wh_state("T24R4VATK")
            alerts = self._r3_admin_alerts()
            fc_held = list(self.fc_calls)
            self._r4_assert_held("T24R4VVIC", "T24R4VATK")
            self.main.db_exec("UPDATE orders SET status='canceled' WHERE id='T24R4VVIC'")
            st2, p2 = self._r3_verify("T24R4VATK", 558012)
            atk_after = self._wh_state("T24R4VATK")
        finally:
            self._restore_statement()
            self._r3_cleanup()
        self.assertEqual(st, 200, p)
        self.assertFalse(p.get("verified"), p)
        self.assertTrue(p.get("manual_review"), p)
        self.assertFalse(atk[0], atk)
        self.assertEqual(atk[1], "pending", atk)
        self.assertEqual(fc_held, [])
        self.assertTrue(alerts, "admin must be alerted")
        self.assertEqual(st2, 200, p2)
        self.assertTrue(p2.get("verified"), p2)
        self.assertEqual(atk_after[2], "tx-r4-vp", atk_after)

    def test_r4_paid_callback_old_victim_blocks_fresh_attacker(self):
        self._r3_cleanup()
        self._r3_order("T24R4PVIC", 558021, "455", created=self._r3_ago(45))
        self._r3_order("T24R4PATK", 558022, "455", created=self._r3_ago(2))
        self._fake_statement([{"id": "tx-r4-paid", "amount": 45500}])
        type(self).sent = []
        try:
            q = _Q("paid_T24R4PATK", 558022)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q})(), _Ctx()))
            atk = self._wh_state("T24R4PATK")
            alerts = self._r3_admin_alerts()
            fc_held = list(self.fc_calls)
            self._r4_assert_held("T24R4PVIC", "T24R4PATK")
            self.main.db_exec("UPDATE orders SET status='canceled' WHERE id='T24R4PVIC'")
            q2 = _Q("paid_T24R4PATK", 558022)
            asyncio.run(self.main.callback(type("Upd", (), {"callback_query": q2})(), _Ctx()))
            atk_after = self._wh_state("T24R4PATK")
        finally:
            self._restore_statement()
            self._r3_cleanup()
        self.assertFalse(atk[0], atk)
        self.assertEqual(atk[1], "pending", atk)
        self.assertFalse(atk[2], atk)
        self.assertTrue(any("ручну перевірку" in str(t) for t in q.edits), q.edits)
        self.assertEqual(fc_held, [])
        self.assertTrue(alerts, "admin must be alerted")
        self.assertEqual(atk_after[2], "tx-r4-paid", atk_after)


D = chr(36)

if __name__ == "__main__":
    unittest.main()
