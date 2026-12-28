#!/usr/bin/env python3
"""Regression tests for the 4th full Mini App / shop audit (12 confirmed bugs)."""
from __future__ import annotations

import asyncio
import base64
import http.client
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
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
UC_PACK = "60 UC - 40 грн"
USER_ID = 884001
HTML_PATH = ROOT / "miniapp.html"

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF" + (20).to_bytes(4, "little") + b"WEBP" + b"\x00" * 16
GIF_BYTES = b"GIF89a" + b"\x00" * 16


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Audit4", "username": "audit4"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEaudit4",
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


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, flags=re.S)


def _extract_js_function(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    if start < 0:
        raise AssertionError(f"missing JS function: {name}")
    i = src.find("{", start)
    depth = 0
    for idx in range(i, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"unclosed JS function: {name}")


class _Msg:
    def __init__(self, photo=None, document=None):
        self.photo = photo
        self.document = document
        self.text = None


class _User:
    def __init__(self, uid, username="admin"):
        self.id = uid
        self.username = username


class _Query:
    def __init__(self, data, uid, photo=None, document=None):
        self.data = data
        self.from_user = _User(uid)
        self.message = _Msg(photo=photo, document=document)
        self.edits = []
        self.caption_edits = []
        self.answers = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))
        return None

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(text)
        return None

    async def edit_message_caption(self, caption=None, **kwargs):
        self.caption_edits.append(caption)
        return None


class _CallbackUpdate:
    def __init__(self, query):
        self.callback_query = query


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text})
        return None


class _Ctx:
    def __init__(self):
        self.bot = _Bot()


class AuditBugfixRound4Tests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    plus = None
    token = None
    tg_calls = None
    orig_tg = None
    orig_verify = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = "/tmp/nezuko-audit-bugfix-round4-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import shop_plus as plus_mod

        cls.main = main_mod
        cls.plus = plus_mod
        cls.tg_calls = []
        cls.orig_tg = main_mod._tg_api_request
        cls.orig_verify = main_mod._ps_verify_and_deliver

        def fake_tg(method, fields=None, files=None, timeout=8):
            cls.tg_calls.append({"method": method, "fields": dict(fields or {}), "files": files or {}})
            return True

        def fake_verify(**kwargs):
            return {
                "verified": False,
                "delivered": False,
                "message": "monobank-verify-ran",
                "monobank_tx_id": None,
                "fazercards_order_id": None,
                "fazercards_status": None,
            }

        main_mod._tg_api_request = fake_tg
        main_mod._ps_verify_and_deliver = fake_verify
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
        if cls.main and cls.orig_tg:
            cls.main._tg_api_request = cls.orig_tg
        if cls.main and cls.orig_verify:
            cls.main._ps_verify_and_deliver = cls.orig_verify
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
        if cls.main:
            cls.main.reset_rate_limits()

    def setUp(self):
        type(self).tg_calls = []
        self.main.reset_rate_limits()
        self.main.invalidate_all_read_caches()
        self.plus.save_settings({"clan_discount_enabled": True, "channel_gate_enabled": False})
        self.main.db_exec("DELETE FROM payment_cards")
        self.main.db_exec("DELETE FROM order_receipts")

        def fake_tg(method, fields=None, files=None, timeout=8):
            type(self).tg_calls.append({"method": method, "fields": dict(fields or {}), "files": files or {}})
            return True

        self.main._tg_api_request = fake_tg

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

    def _pack_amount(self):
        quote = self.plus.quote_pubg_order(USER_ID, [UC_PACK], 0)
        return int(quote.get("final_price") or self.main.get_effective_price(UC_PACK))

    def _add_card(self, bank_name="ПУМБ", card_number="4149439012345678"):
        status, payload = self._admin(
            "/api/admin/add-card",
            method="POST",
            body={"bank_name": bank_name, "card_number": card_number, "holder_name": "Тест", "note": ""},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        status, cards = self._admin("/api/admin/cards")
        match = [c for c in cards.get("cards") or [] if c.get("bank_name") == bank_name]
        self.assertTrue(match, cards)
        return match[-1]

    def _upload_png(self):
        status, uploaded = self._user(
            "/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(PNG_BYTES).decode("ascii"), "receipt_mime": "image/png"},
        )
        self.assertEqual(status, 200, uploaded)
        self.assertTrue(uploaded.get("receipt_id"), uploaded)
        return uploaded["receipt_id"]

    def _submit_extra_order(self, card, receipt_id=None, receipt_url=None):
        body = {
            "user_id": USER_ID,
            "username": "audit4",
            "pack": UC_PACK,
            "player_id": "51234001",
            "player_nick": "Audit4",
            "amount": self._pack_amount(),
            "payment_card_id": str(card["id"]),
            "payment_bank": card["bank_name"],
        }
        if receipt_id:
            body["receipt_id"] = receipt_id
        if receipt_url:
            body["receipt_url"] = receipt_url
        return self._user("/api/submit-order", method="POST", body=body)

    def test_01_ok_no_callbacks_edit_photo_receipt_captions(self):
        self.assertTrue(callable(self.main._edit_cb_message))

        card = self._add_card()
        receipt_id = self._upload_png()
        status, payload = self._submit_extra_order(card, receipt_id=receipt_id)
        self.assertEqual(status, 200, payload)
        order_id = payload["order_id"]

        query_ok = _Query(f"ok_{order_id}", OWNER_ID, photo=[{"file_id": "p"}])
        asyncio.run(self.main.callback(_CallbackUpdate(query_ok), _Ctx()))
        self.assertTrue(query_ok.caption_edits, query_ok.caption_edits)
        self.assertFalse(query_ok.edits)
        self.assertTrue(any("виконано" in (text or "") for text in query_ok.caption_edits))
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "done")

        query_ok_again = _Query(f"ok_{order_id}", OWNER_ID, photo=[{"file_id": "p"}])
        asyncio.run(self.main.callback(_CallbackUpdate(query_ok_again), _Ctx()))
        self.assertTrue(any("вже виконано" in (text or "") or "вже оброблено" in (text or "") for text in query_ok_again.caption_edits))
        self.assertFalse(query_ok_again.edits)

        status, payload = self._submit_extra_order(card, receipt_url="https://example.com/r4")
        self.assertEqual(status, 200, payload)
        query_no = _Query(f"no_{payload['order_id']}", OWNER_ID, document={"file_id": "d"})
        asyncio.run(self.main.callback(_CallbackUpdate(query_no), _Ctx()))
        self.assertTrue(any("відхилено" in (text or "") for text in query_no.caption_edits), query_no.caption_edits)
        self.assertFalse(query_no.edits)

        query_text = _Query(f"no_{payload['order_id']}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(query_text), _Ctx()))
        self.assertTrue(query_text.edits)
        self.assertFalse(query_text.caption_edits)

    def test_02_sendphoto_failure_falls_back_and_keeps_admin_notified(self):
        self.assertEqual(self.main._receipt_image_ext("image/jpeg"), "jpg")
        self.assertEqual(self.main._receipt_image_ext("image/png"), "png")
        self.assertEqual(self.main._receipt_image_ext("image/webp"), "webp")
        self.assertEqual(self.main._receipt_image_ext("image/gif"), "gif")

        def flaky_tg(method, fields=None, files=None, timeout=8):
            type(self).tg_calls.append({"method": method, "fields": dict(fields or {}), "files": files or {}})
            if method == "sendPhoto":
                raise RuntimeError("photo boom")
            if method == "sendDocument":
                raise RuntimeError("document boom")
            return True

        self.main._tg_api_request = flaky_tg
        card = self._add_card()
        receipt_id = self._upload_png()
        type(self).tg_calls = []
        status, payload = self._submit_extra_order(card, receipt_id=receipt_id)
        self.assertEqual(status, 200, payload)
        methods = [c["method"] for c in self.tg_calls]
        self.assertIn("sendPhoto", methods)
        self.assertIn("sendDocument", methods)
        self.assertIn("sendMessage", methods)
        fallback = [c for c in self.tg_calls if c["method"] == "sendMessage"][-1]
        text = fallback["fields"].get("text") or ""
        self.assertIn("Не вдалося прикріпити скрін квитанції", text)
        self.assertIn(payload["order_id"], text)
        notified = self.main.db_query_one("SELECT notified_admin FROM orders WHERE id=?", (payload["order_id"],))
        self.assertEqual(int(notified[0] or 0), 1)

        def photo_fails_doc_ok(method, fields=None, files=None, timeout=8):
            type(self).tg_calls.append({"method": method, "fields": dict(fields or {}), "files": files or {}})
            if method == "sendPhoto":
                raise RuntimeError("photo boom")
            return True

        self.main._tg_api_request = photo_fails_doc_ok
        type(self).tg_calls = []
        status, payload = self._submit_extra_order(card, receipt_id=self._upload_png())
        self.assertEqual(status, 200, payload)
        methods = [c["method"] for c in self.tg_calls]
        self.assertEqual(methods[:2], ["sendPhoto", "sendDocument"])
        doc = [c for c in self.tg_calls if c["method"] == "sendDocument"][0]
        filename = ((doc.get("files") or {}).get("document") or {}).get("filename")
        self.assertEqual(filename, "receipt.png")

        status, uploaded = self._user(
            "/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(WEBP_BYTES).decode("ascii")},
        )
        self.assertEqual(status, 200, uploaded)
        self.main._tg_api_request = lambda method, fields=None, files=None, timeout=8: type(self).tg_calls.append(
            {"method": method, "fields": dict(fields or {}), "files": files or {}}
        ) or True
        type(self).tg_calls = []
        status, tg_payload = self._user(
            "/api/submit-tg-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "username": "audit4",
                "pack": "⭐ 100 Зірок Telegram",
                "tg_tag": "@audit4user",
                "payment_card_id": str(card["id"]),
                "receipt_id": uploaded["receipt_id"],
            },
        )
        self.assertEqual(status, 200, tg_payload)
        photo = [c for c in self.tg_calls if c["method"] == "sendPhoto"]
        self.assertTrue(photo, self.tg_calls)
        filename = ((photo[0].get("files") or {}).get("photo") or {}).get("filename")
        self.assertEqual(filename, "receipt.webp")

    def test_03_verify_payment_skips_monobank_for_extra_cards(self):
        called = {"n": 0}

        def tracking_verify(**kwargs):
            called["n"] += 1
            return {
                "verified": False,
                "delivered": False,
                "message": "monobank-verify-ran",
                "monobank_tx_id": None,
                "fazercards_order_id": None,
                "fazercards_status": None,
            }

        self.main._ps_verify_and_deliver = tracking_verify
        card = self._add_card()
        status, payload = self._submit_extra_order(card, receipt_url="https://example.com/verify-guard")
        self.assertEqual(status, 200, payload)
        # verify-payment now requires the order owner's signed initData.
        status, verified = self._user(
            "/api/verify-payment",
            method="POST",
            body={"order_id": payload["order_id"]},
        )
        self.assertEqual(status, 200, verified)
        self.assertTrue(verified.get("ok"), verified)
        self.assertFalse(verified.get("verified"))
        self.assertEqual(verified.get("message"), "Для цієї картки оплату перевіряє адмін за квитанцією")
        self.assertEqual(called["n"], 0)

        status, mono = self._user(
            "/api/submit-order",
            method="POST",
            body={
                "user_id": USER_ID,
                "username": "audit4",
                "pack": UC_PACK,
                "player_id": "51234002",
                "amount": self._pack_amount(),
                "payment_card_id": "monobank",
                "payment_bank": "Monobank",
            },
        )
        self.assertEqual(status, 200, mono)
        # Leftover pending orders from other modules sharing the DB must not make the amount ambiguous.
        self.main.db_exec("UPDATE orders SET status='cancelled' WHERE status='pending' AND id<>?", (mono["order_id"],))
        status, verified_mono = self._user(
            "/api/verify-payment",
            method="POST",
            body={"order_id": mono["order_id"]},
        )
        self.assertEqual(status, 200, verified_mono)
        self.assertEqual(verified_mono.get("message"), "monobank-verify-ran")
        self.assertEqual(called["n"], 1)
        self.main._ps_verify_and_deliver = lambda **kwargs: {
            "verified": False,
            "delivered": False,
            "message": "monobank-verify-ran",
            "monobank_tx_id": None,
            "fazercards_order_id": None,
            "fazercards_status": None,
        }

    def test_04_miniapp_clears_receipt_inputs_after_submit_and_reset(self):
        html = _html()
        self.assertIn("function clearReceiptInputs(prefix)", html)
        self.assertIn("function clearAllReceiptInputs()", html)
        clear_fn = _extract_js_function(html, "clearReceiptInputs")
        self.assertIn("URL.revokeObjectURL", clear_fn)
        self.assertIn("_receiptFiles[prefix] = null", clear_fn)
        self.assertIn("ReceiptFile", clear_fn)
        self.assertIn("ReceiptUrl", clear_fn)
        self.assertIn("ReceiptPreview", clear_fn)
        self.assertIn("clearReceiptInputs('pay')", _extract_js_function(html, "submitOrder"))
        self.assertIn("clearReceiptInputs('tgPay')", _extract_js_function(html, "submitTgOrder"))
        self.assertNotIn("submitGiftOrder", html)
        self.assertNotIn("shopGifts", html)
        self.assertIn("clearAllReceiptInputs()", _extract_js_function(html, "resetShop"))

    def test_05_store_receipt_prunes_rows_older_than_72_hours(self):
        old_id = "oldreceipt000001"
        keep_id = "keepreceipt00001"
        old_ts = (datetime.now() - timedelta(hours=73)).strftime("%Y-%m-%d %H:%M:%S")
        keep_ts = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT INTO order_receipts (id, user_id, mime, image_b64, created_at) VALUES (?,?,?,?,?)",
            (old_id, USER_ID, "image/png", base64.b64encode(PNG_BYTES).decode("ascii"), old_ts),
        )
        self.main.db_exec(
            "INSERT INTO order_receipts (id, user_id, mime, image_b64, created_at) VALUES (?,?,?,?,?)",
            (keep_id, USER_ID, "image/png", base64.b64encode(PNG_BYTES).decode("ascii"), keep_ts),
        )
        new_id = self.main._store_receipt(USER_ID, PNG_BYTES, "image/png")
        self.assertIsNone(self.main.db_query_one("SELECT id FROM order_receipts WHERE id=?", (old_id,)))
        self.assertIsNotNone(self.main.db_query_one("SELECT id FROM order_receipts WHERE id=?", (keep_id,)))
        self.assertIsNotNone(self.main.db_query_one("SELECT id FROM order_receipts WHERE id=?", (new_id,)))

    def test_06_services_all_pill_is_preserved_on_inner_tab_click(self):
        fn = _extract_js_function(_html(), "activateServicePane")
        self.assertIn("recalledPill('svc-cat') === 'all'", fn)
        self.assertIn("SVC_CAT_BY_PANE[pane]", fn)

    def test_07_admin_orders_include_receipt_id_and_receipt_api(self):
        card = self._add_card()
        receipt_id = self._upload_png()
        status, payload = self._submit_extra_order(card, receipt_id=receipt_id)
        self.assertEqual(status, 200, payload)
        order_id = payload["order_id"]

        status, orders = self._admin("/api/admin/orders")
        self.assertEqual(status, 200, orders)
        match = [o for o in orders.get("orders") or [] if o.get("id") == order_id]
        self.assertTrue(match, orders)
        self.assertEqual(match[0].get("receipt_id"), receipt_id)

        status, search = self._admin("/api/admin/search-orders?status=pending&limit=50")
        self.assertEqual(status, 200, search)
        match = [o for o in search.get("orders") or [] if o.get("id") == order_id]
        self.assertTrue(match, search)
        self.assertEqual(match[0].get("receipt_id"), receipt_id)

        status, found = self._admin(f"/api/admin/find?order_id={order_id}")
        self.assertEqual(status, 200, found)
        found_orders = found.get("orders") or [found.get("order")]
        self.assertEqual(found_orders[0].get("receipt_id"), receipt_id)

        status, denied = _http_json(
            f"{self.base}/api/admin/receipt",
            method="POST",
            body={"receipt_id": receipt_id},
        )
        self.assertEqual(status, 403, denied)

        status, receipt = self._admin("/api/admin/receipt", method="POST", body={"receipt_id": receipt_id})
        self.assertEqual(status, 200, receipt)
        self.assertTrue(receipt.get("ok"), receipt)
        self.assertTrue(str(receipt.get("data_url") or "").startswith("data:image/png;base64,"))

        html = _html()
        self.assertIn("🧾 Скрін чека", html)
        self.assertIn("/api/admin/receipt", html)
        self.assertIn("function showAdminReceipt(", html)
        self.assertIn("o.receipt_id", _extract_js_function(html, "loadAOrders"))
        self.assertIn("o.receipt_id", _extract_js_function(html, "doFind"))

    def test_08_paid_spin_copies_monobank_card_not_shop_selection(self):
        html = _html()
        self.assertIn('id="paidSpinCardNumber"', html)
        self.assertIn("copyPaidSpinCard()", html)
        self.assertNotIn('onclick="copyCard()">4874 0700 2036 7247', html)
        copy_fn = _extract_js_function(html, "copyPaidSpinCard")
        self.assertNotIn("selectedPayCard()", copy_fn)
        self.assertIn("paidSpinCardNumber", copy_fn)
        req_fn = _extract_js_function(html, "reqPaidSpin")
        self.assertIn("renderPaidSpinCard()", req_fn)
        self.assertIn("/api/payment-cards", req_fn)

    def test_09_invalid_content_length_returns_400(self):
        parsed = urlparse(self.base)
        for bad in ("-1", "abc", "-20"):
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=8)
            conn.putrequest("POST", "/api/check-admin")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", bad)
            conn.endheaders()
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()
            self.assertEqual(resp.status, 400, f"{bad}: {resp.status} {body}")

    def test_10_admin_cards_ui_keeps_custom_mono_named_cards(self):
        html = _html()
        load_fn = _extract_js_function(html, "loadACards")
        self.assertIn("c.id !== 'monobank'", load_fn)
        self.assertNotIn("!c.is_monobank", load_fn)
        card = self._add_card(bank_name="Моно каса", card_number="4149439099998888")
        status, cards = self._admin("/api/admin/cards")
        self.assertEqual(status, 200, cards)
        match = [c for c in cards.get("cards") or [] if c.get("id") == card["id"]]
        self.assertTrue(match, cards)
        self.assertTrue(match[0].get("is_monobank"))
        self.assertNotEqual(match[0].get("id"), "monobank")

    def test_11_bank_name_is_sanitized_and_bounded(self):
        dirty = "ПУМБ\x00" + ("X" * 80)
        status, payload = self._admin(
            "/api/admin/add-card",
            method="POST",
            body={"bank_name": dirty, "card_number": "4149439011112222"},
        )
        self.assertEqual(status, 200, payload)
        status, cards = self._admin("/api/admin/cards")
        added = [c for c in cards.get("cards") or [] if str(c.get("card_number")) == "4149439011112222"]
        self.assertTrue(added, cards)
        self.assertNotIn("\x00", added[0]["bank_name"])
        self.assertLessEqual(len(added[0]["bank_name"]), 60)
        self.assertTrue(added[0]["bank_name"].startswith("ПУМБ"))

        status, payload = self._admin(
            "/api/admin/update-card",
            method="POST",
            body={
                "card_id": added[0]["id"],
                "bank_name": "А-Банк\x07" + ("Y" * 80),
                "card_number": "4149439011112222",
            },
        )
        self.assertEqual(status, 200, payload)
        status, cards = self._admin("/api/admin/cards")
        updated = [c for c in cards.get("cards") or [] if c.get("id") == added[0]["id"]][0]
        self.assertNotIn("\x07", updated["bank_name"])
        self.assertLessEqual(len(updated["bank_name"]), 60)
        self.assertTrue(updated["bank_name"].startswith("А-Банк"))

    def test_12_admin_tab_open_dedupes_loads_and_guards_pane(self):
        html = _html()
        self.assertNotIn("Promise.all([loadAOrders(), updateAdminBadge()])", html)
        open_fn = _extract_js_function(html, "openAdminPane")
        self.assertIn("if (!adminPass) return;", open_fn)
        self.assertIn("activateAdminPane", open_fn)
        login_idx = html.find("function aLogin()")
        login_chunk = html[login_idx : login_idx + 500]
        self.assertNotIn("loadAOrders()", login_chunk)

    def test_miniapp_inline_js_parses_with_node(self):
        scripts = _inline_scripts(_html())
        self.assertTrue(scripts, "miniapp.html is missing an inline <script> block")
        extracted = ROOT / "tests" / "_miniapp_round4_extract.js"
        try:
            extracted.write_text("\n".join(scripts), encoding="utf-8")
            result = subprocess.run(
                ["node", "--check", str(extracted)],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        finally:
            if extracted.exists():
                extracted.unlink()


if __name__ == "__main__":
    unittest.main()
