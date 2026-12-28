#!/usr/bin/env python3
"""Automatic on-chain verification of incoming GRAM / USDT (TON) payments."""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKENFORSECURITYTESTS")
os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password")
os.environ.setdefault("DISABLE_BOT", "1")
os.environ.setdefault("OWNER_ID", "1440236609")
if not os.environ.get("DATA_DIR"):
    os.environ["DATA_DIR"] = "/tmp/nezuko-crypto-auto-verify-tests"
os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
os.chdir(ROOT)

from auth_security import build_telegram_init_data  # noqa: E402
import crypto_verifier as cv  # noqa: E402
import main as main_mod  # noqa: E402
import fragment_delivery  # noqa: E402

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
USER_ID = 991001
GRAM_ADDR = "EQAREREREREREREREREREREREREREREREREREREREREREeYT"
USDT_ADDR = "UQAiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIsAH"
OTHER_ADDR = "UQDkYhRESHz-NlqcM8BcP02rVEv3JdioZcngjpJGQT6Y5N17"
USDT_MASTER_RAW = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"
FAKE_MASTER = "0:" + "ab" * 32


def raw_of(addr):
    return cv._b64_addr_key(addr)


def signed(user_id):
    user = json.dumps({"id": user_id, "first_name": "C", "username": "cu"}, separators=(",", ":"))
    return build_telegram_init_data({"auth_date": str(int(time.time())), "query_id": "AAcav", "user": user}, BOT_TOKEN)


def http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


def text_comment_boc(text):
    """Build a minimal single-cell BoC with a text comment (op 0 + utf8)."""
    data = b"\x00\x00\x00\x00" + text.encode("utf-8")
    cell = bytes([0, len(data) * 2]) + data
    header = b"\xb5\xee\x9c\x72" + bytes([1, 1, 1, 1, 0, len(cell), 0])
    return base64.b64encode(header + cell).decode()


def b64hash(hexhash):
    return base64.b64encode(bytes.fromhex(hexhash)).decode()


def native_tx(wallet, value_nano, comment, utime, tx_hex, *, bounced=False, aborted=False, source=OTHER_ADDR, out_bounced=False):
    return {
        "hash": b64hash(tx_hex),
        "now": utime,
        "account": raw_of(wallet),
        "description": {"type": "ord", "aborted": aborted, "compute_ph": {"skipped": False, "success": not aborted}},
        "in_msg": {
            "source": raw_of(source) if source else None,
            "destination": raw_of(wallet),
            "value": str(value_nano),
            "bounced": bounced,
            "message_content": {"decoded": {"@type": "text_comment", "type": "text_comment", "comment": comment}} if comment is not None else {"decoded": {"@type": "empty_cell"}},
        },
        "out_msgs": ([{"destination": raw_of(OTHER_ADDR), "value": "1", "bounced": True}] if out_bounced else []),
    }


def jetton_tx(wallet, micro, comment, utime, tx_hex, *, master=USDT_MASTER_RAW, aborted=False, destination=None, decoded=True):
    item = {
        "destination": raw_of(destination or wallet),
        "source": raw_of(OTHER_ADDR),
        "amount": str(micro),
        "jetton_master": master,
        "transaction_hash": b64hash(tx_hex),
        "transaction_now": utime,
        "transaction_aborted": aborted,
        "forward_payload": text_comment_boc(comment) if comment is not None else None,
        "decoded_forward_payload": ({"@type": "text_comment", "comment": comment, "type": "text_comment"} if (decoded and comment is not None) else None),
    }
    return item


class FakeChain:
    def __init__(self):
        self.calls = []
        self.native = []
        self.jettons = []
        self.toncenter_down = False
        self.tonapi_native = []
        self.tonapi_events = []

    def __call__(self, url, headers=None, timeout=10):
        self.calls.append(url)
        if "toncenter.com" in url:
            if self.toncenter_down:
                return 503, None
            if "/api/v3/transactions" in url:
                return 200, {"transactions": list(self.native), "address_book": {}}
            if "/api/v3/jetton/transfers" in url:
                return 200, {"jetton_transfers": list(self.jettons), "address_book": {}, "metadata": {}}
        if "tonapi.io" in url:
            if "/blockchain/accounts/" in url:
                return 200, {"transactions": list(self.tonapi_native)}
            if "/events" in url:
                return 200, {"events": list(self.tonapi_events)}
        return 404, None


class CryptoAutoVerifyTests(unittest.TestCase):
    server = None

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.chain = FakeChain()
        cv.set_http_impl(self.chain)
        self.scheduled = []
        self.sent = []
        self.p1 = patch.object(fragment_delivery, "maybe_schedule_for_paid_order", side_effect=lambda oid: self.scheduled.append(oid))
        self.p1.start()
        self.p2 = patch.object(main_mod, "_send_tg_message", side_effect=lambda chat, text, **kw: self.sent.append((chat, text)) or True)
        self.p2.start()
        main_mod.reset_rate_limits()
        main_mod.db_exec("DELETE FROM orders WHERE id LIKE 'CAV%'")
        main_mod.db_exec("DELETE FROM crypto_verified_txs")
        self.counter = 0

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()
        cv.set_http_impl(None)

    def make_order(self, currency="GRAM", crypto_amount="1.50", memo=None, wallet=None, amount="50", created=None, status="pending", verified=0, user=USER_ID):
        self.counter += 1
        oid = f"CAV{self.counter:04d}{int(time.time()) % 1000:03d}"
        method = "crypto_gram" if currency == "GRAM" else "crypto_usdt_ton"
        wallet = wallet or (GRAM_ADDR if currency == "GRAM" else USDT_ADDR)
        created = created or main_mod.created_at_now()
        main_mod.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_method) VALUES (?,?,?,?,?,?,?,?,?)",
            (oid, "cu", "⭐ 50 Зірок Telegram", status, user, "@cu", created, amount, method),
        )
        main_mod.db_exec(
            "UPDATE orders SET crypto_currency=?, crypto_amount=?, crypto_wallet_address=?, crypto_memo=?, payment_verified=? WHERE id=?",
            (currency, crypto_amount, wallet, oid if memo is None else memo, verified, oid),
        )
        return oid

    def order(self, oid):
        return main_mod._crypto_order_row(oid)

    def now(self):
        return int(time.time()) + 5

    def claimed(self):
        return main_mod.db_query("SELECT tx_hash, order_id FROM crypto_verified_txs")

    # ── happy paths ──
    def test_native_gram_match_verifies_and_schedules(self):
        oid = self.make_order("GRAM", "1.50")
        self.chain.native = [native_tx(GRAM_ADDR, 1_500_000_000, oid, self.now(), "11" * 32)]
        res = main_mod.verify_crypto_order(oid)
        self.assertTrue(res["verified"], res)
        row = self.order(oid)
        self.assertEqual(row["payment_verified"], 1)
        self.assertEqual(row["crypto_tx_hash"], "11" * 32)
        self.assertEqual(self.claimed(), [("11" * 32, oid)])
        self.assertEqual(self.scheduled, [oid])
        self.assertTrue(any("підтверджена" in t for _, t in self.sent))
        self.assertTrue(any("АВТО-ПЕРЕВІРКА КРИПТИ" in t for _, t in self.sent))

    def test_usdt_jetton_match_raw_and_friendly_master_and_boc_comment(self):
        for i, (master, decoded) in enumerate([(USDT_MASTER_RAW, True), (cv.USDT_TON_JETTON_MASTER, False)]):
            oid = self.make_order("USDT_TON", "2.00")
            h = f"{i + 2:02x}" * 32
            self.chain.jettons = [jetton_tx(USDT_ADDR, 2_000_000, oid.lower(), self.now(), h, master=master, decoded=decoded)]
            res = main_mod.verify_crypto_order(oid)
            self.assertTrue(res["verified"], (master, decoded, res))
            self.assertIn(oid, self.scheduled)
        self.assertEqual(len(self.scheduled), 2)

    def test_boc_decoder(self):
        self.assertEqual(cv.decode_text_comment_boc(text_comment_boc("ABC123")), "ABC123")
        self.assertEqual(cv.decode_text_comment_boc("te6cckEBAQEAAgAAAEysuc0="), "")

    # ── security ──
    def test_replay_same_tx_cannot_verify_second_order(self):
        a = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, a, self.now(), "aa" * 32)]
        self.assertTrue(main_mod.verify_crypto_order(a)["verified"])
        # Same tx hash but comment equal to another order's memo (e.g. forged duplicate record)
        b = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, b, self.now(), "aa" * 32)]
        res = main_mod.verify_crypto_order(b)
        self.assertFalse(res["verified"], res)
        self.assertEqual(self.order(b)["payment_verified"], 0)
        self.assertEqual(self.scheduled, [a])

    def test_duplicate_and_concurrent_verification_schedules_once(self):
        oid = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, oid, self.now(), "bb" * 32)]
        results = []
        threads = [threading.Thread(target=lambda: results.append(main_mod.verify_crypto_order(oid))) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        main_mod.verify_crypto_order(oid)
        main_mod.poll_pending_crypto_orders_once()
        self.assertEqual(self.scheduled, [oid])
        self.assertEqual(len(self.claimed()), 1)

    def test_fake_jetton_wrong_master_rejected(self):
        oid = self.make_order("USDT_TON", "2.00")
        self.chain.jettons = [jetton_tx(USDT_ADDR, 5_000_000, oid, self.now(), "cc" * 32, master=FAKE_MASTER)]
        self.assertFalse(main_mod.verify_crypto_order(oid)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_underpayment_rejected(self):
        g = self.make_order("GRAM", "1.50")
        self.chain.native = [native_tx(GRAM_ADDR, 1_500_000_000 - 100_000, g, self.now(), "d1" * 32)]
        self.assertFalse(main_mod.verify_crypto_order(g)["verified"])
        u = self.make_order("USDT_TON", "2.00")
        self.chain.jettons = [jetton_tx(USDT_ADDR, 1_990_000, u, self.now(), "d2" * 32)]
        self.assertFalse(main_mod.verify_crypto_order(u)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_wrong_missing_or_substring_memo_rejected(self):
        for i, comment in enumerate([None, "", "OTHER", None]):
            oid = self.make_order("GRAM", "1.00")
            c = f"MY-{oid}-EXTRA" if i == 3 else comment
            self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, c, self.now(), f"e{i}" * 32)]
            self.assertFalse(main_mod.verify_crypto_order(oid)["verified"], c)
        no_memo = self.make_order("GRAM", "1.00", memo="")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, "", self.now(), "ef" * 32)]
        self.assertFalse(main_mod.verify_crypto_order(no_memo)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_bounced_or_aborted_rejected(self):
        a = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, a, self.now(), "f1" * 32, bounced=True)]
        self.assertFalse(main_mod.verify_crypto_order(a)["verified"])
        b = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, b, self.now(), "f2" * 32, aborted=True)]
        self.assertFalse(main_mod.verify_crypto_order(b)["verified"])
        c = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, c, self.now(), "f3" * 32, out_bounced=True)]
        self.assertFalse(main_mod.verify_crypto_order(c)["verified"])
        d = self.make_order("USDT_TON", "1.00")
        self.chain.jettons = [jetton_tx(USDT_ADDR, 1_000_000, d, self.now(), "f4" * 32, aborted=True)]
        self.assertFalse(main_mod.verify_crypto_order(d)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_old_transaction_rejected(self):
        oid = self.make_order("GRAM", "1.00")
        created = cv.order_created_ts(self.order(oid)["created_at"])
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, oid, int(created) - 3600, "a1" * 32)]
        self.assertFalse(main_mod.verify_crypto_order(oid)["verified"])
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, oid, int(created) - 30, "a2" * 32)]
        self.assertTrue(main_mod.verify_crypto_order(oid)["verified"])

    def test_outgoing_or_wrong_destination_rejected(self):
        oid = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, oid, self.now(), "b1" * 32, source=None)]
        self.assertFalse(main_mod.verify_crypto_order(oid)["verified"])
        u = self.make_order("USDT_TON", "1.00")
        self.chain.jettons = [jetton_tx(USDT_ADDR, 1_000_000, u, self.now(), "b2" * 32, destination=OTHER_ADDR)]
        self.assertFalse(main_mod.verify_crypto_order(u)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_zero_amount_order_rejected(self):
        oid = self.make_order("GRAM", "0", amount="0")
        self.chain.native = [native_tx(GRAM_ADDR, 1, oid, self.now(), "c1" * 32)]
        res = main_mod.verify_crypto_order(oid)
        self.assertFalse(res["verified"])
        self.assertEqual(self.chain.calls, [])
        oid2 = self.make_order("GRAM", "1.00", amount="0")
        self.assertFalse(main_mod.verify_crypto_order(oid2)["verified"])
        self.assertEqual(self.scheduled, [])

    def test_toncenter_down_falls_back_to_tonapi(self):
        oid = self.make_order("GRAM", "1.00")
        self.chain.toncenter_down = True
        self.chain.tonapi_native = [{
            "hash": "9a" * 32, "utime": self.now(), "success": True, "aborted": False,
            "account": {"address": raw_of(GRAM_ADDR)},
            "in_msg": {"msg_type": "int_msg", "source": {"address": raw_of(OTHER_ADDR)},
                       "destination": {"address": raw_of(GRAM_ADDR)}, "value": 1_000_000_000,
                       "bounced": False, "decoded_op_name": "text_comment", "decoded_body": {"text": oid}},
            "out_msgs": [],
        }]
        self.assertTrue(main_mod.verify_crypto_order(oid)["verified"])
        u = self.make_order("USDT_TON", "3.00")
        self.chain.tonapi_events = [{
            "event_id": "8b" * 32, "timestamp": self.now(), "in_progress": False,
            "actions": [{"type": "JettonTransfer", "status": "ok", "base_transactions": ["01" * 32],
                         "JettonTransfer": {"recipient": {"address": raw_of(USDT_ADDR)}, "amount": "3000000",
                                            "comment": u, "jetton": {"address": USDT_MASTER_RAW}}}],
        }]
        self.assertTrue(main_mod.verify_crypto_order(u)["verified"])
        self.assertTrue(any("tonapi.io" in c for c in self.chain.calls))
        self.assertEqual(sorted(self.scheduled), sorted([oid, u]))

    # ── API ──
    def test_verify_payment_endpoint_crypto_and_monobank_untouched(self):
        oid = self.make_order("GRAM", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, oid, self.now(), "77" * 32)]
        st, res = http_json(f"{self.base}/api/verify-payment", "POST", {"order_id": oid}, {"X-Telegram-Init-Data": signed(USER_ID)})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["verified"], res)
        st, res = http_json(f"{self.base}/api/verify-payment", "POST", {"order_id": oid}, {"X-Telegram-Init-Data": signed(USER_ID + 1)})
        self.assertEqual(st, 403, res)

        mono = "CAVMONO1"
        main_mod.db_exec("DELETE FROM orders WHERE id=?", (mono,))
        main_mod.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_bank, payment_card_id, payment_method) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (mono, "cu", "60 UC", "pending", USER_ID, "123", main_mod.created_at_now(), "50", "Monobank", "monobank", "card"),
        )
        self.chain.calls.clear()
        with patch.object(main_mod, "_ps_verify_and_deliver", return_value={"verified": False, "message": "mono-checked"}) as ps:
            st, res = http_json(f"{self.base}/api/verify-payment", "POST", {"order_id": mono}, {"X-Telegram-Init-Data": signed(USER_ID)})
        self.assertEqual(st, 200, res)
        self.assertEqual(res.get("message"), "mono-checked")
        self.assertEqual(ps.call_count, 1)
        self.assertEqual(self.chain.calls, [])

    def test_submit_crypto_order_without_receipt_gets_unique_memo(self):
        main_mod.db_exec("DELETE FROM crypto_wallets")
        main_mod._ensure_crypto_wallet_rows()
        main_mod.db_exec("UPDATE crypto_wallets SET address=?, enabled=1, memo='' WHERE code='GRAM'", (GRAM_ADDR,))
        import crypto_rates
        def fake_rates(url, timeout=4.5):
            if "USDTUAH" in url:
                return json.dumps({"price": "40"})
            if "GRAMUSDT" in url:
                return json.dumps({"price": "0.75"})
            raise TimeoutError(url)
        crypto_rates.set_fetch_impl(fake_rates)
        crypto_rates.reset_cache()
        main_mod.set_setting("fragment_auto_price_enabled", "0")
        try:
            st, res = http_json(
                f"{self.base}/api/submit-tg-order", "POST",
                {"user_id": USER_ID, "username": "cu", "pack": "⭐ 100 Зірок Telegram", "tg_tag": "@cu", "payment_method": "crypto_gram"},
                {"X-Telegram-Init-Data": signed(USER_ID)},
            )
        finally:
            crypto_rates.set_fetch_impl(None)
            crypto_rates.reset_cache()
        self.assertEqual(st, 200, res)
        oid = res["order_id"]
        self.assertEqual(res["crypto_payment"]["memo"], oid)
        self.assertEqual(res["crypto_payment"]["wallet_address"], GRAM_ADDR)
        row = self.order(oid)
        self.assertEqual(row["crypto_memo"], oid)
        main_mod.db_exec("DELETE FROM orders WHERE id=?", (oid,))

    # ── poller ──
    def test_poller_no_orders_no_http_and_batches(self):
        main_mod.db_exec("UPDATE orders SET status='done' WHERE payment_method LIKE 'crypto_%'")
        self.chain.calls.clear()
        out = main_mod.poll_pending_crypto_orders_once()
        self.assertEqual(out["orders"], 0)
        self.assertEqual(self.chain.calls, [])

        a = self.make_order("GRAM", "1.00")
        b = self.make_order("GRAM", "2.00")
        c = self.make_order("USDT_TON", "1.00")
        self.chain.native = [native_tx(GRAM_ADDR, 1_000_000_000, a, self.now(), "51" * 32)]
        self.chain.jettons = []
        self.chain.calls.clear()
        out = main_mod.poll_pending_crypto_orders_once()
        self.assertEqual(out["orders"], 3, out)
        self.assertEqual(len(self.chain.calls), 2, self.chain.calls)
        self.assertEqual(self.scheduled, [a])
        self.assertEqual(self.order(b)["payment_verified"], 0)
        self.assertEqual(self.order(c)["payment_verified"], 0)
        for oid in (a, b, c):
            main_mod.db_exec("UPDATE orders SET status='done' WHERE id=?", (oid,))


if __name__ == "__main__":
    unittest.main()
