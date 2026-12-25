#!/usr/bin/env python3
"""Multi-bank cards, receipt proof, and Monobank backward compatibility."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
UC_PACK = "60 UC - 40 грн"
USER_ID = 883101
OTHER_USER = 883102

# 1x1 PNG
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Bank", "username": "bankuser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEbank",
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


def _http_multipart(url, fields, files, headers=None):
    boundary = "----TestBoundaryMultiBank"
    chunks = []
    for key, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    for key, fileinfo in files.items():
        filename, content_type, data = fileinfo
        chunks.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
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


class MultiBankCardTests(unittest.TestCase):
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
        os.environ["DATA_DIR"] = "/tmp/nezuko-multi-bank-tests"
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

    def setUp(self):
        type(self).tg_calls = []
        self.main.reset_rate_limits()
        self.main.invalidate_all_read_caches()
        self.plus.save_settings({"clan_discount_enabled": True, "channel_gate_enabled": False})
        self.main.db_exec("DELETE FROM payment_cards")
        self.main.db_exec("DELETE FROM order_receipts")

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

    def _add_pumb(self, **extra):
        body = {
            "bank_name": "ПУМБ",
            "card_number": "4149439012345678",
            "holder_name": "Іван Петренко",
            "note": "Приватна каса",
        }
        body.update(extra)
        status, payload = self._admin("/api/admin/add-card", method="POST", body=body)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        status, cards = self._admin("/api/admin/cards")
        self.assertEqual(status, 200, cards)
        match = [c for c in cards.get("cards") or [] if c.get("bank_name") == body["bank_name"]]
        self.assertTrue(match, cards)
        return match[-1]

    def _order_body(self, **extra):
        body = {
            "user_id": USER_ID,
            "username": "bankuser",
            "pack": UC_PACK,
            "player_id": "51230999",
            "player_nick": "BankNick",
            "amount": self._pack_amount(),
        }
        body.update(extra)
        return body

    def test_admin_card_crud_requires_admin_auth(self):
        status, payload = _http_json(f"{self.base}/api/admin/cards")
        self.assertEqual(status, 403, payload)
        status, payload = _http_json(
            f"{self.base}/api/admin/add-card",
            method="POST",
            body={"bank_name": "ПУМБ", "card_number": "4149439012345678"},
        )
        self.assertEqual(status, 403, payload)
        status, payload = _http_json(
            f"{self.base}/api/admin/update-card",
            method="POST",
            body={"card_id": 1, "bank_name": "ПУМБ", "card_number": "4149439012345678"},
        )
        self.assertEqual(status, 403, payload)
        status, payload = _http_json(
            f"{self.base}/api/admin/toggle-card",
            method="POST",
            body={"card_id": 1},
        )
        self.assertEqual(status, 403, payload)
        status, payload = _http_json(
            f"{self.base}/api/admin/delete-card",
            method="POST",
            body={"card_id": 1},
        )
        self.assertEqual(status, 403, payload)

    def test_admin_can_add_edit_toggle_and_delete_extra_card(self):
        card = self._add_pumb()
        self.assertEqual(card["holder_name"], "Іван Петренко")
        self.assertEqual(card["note"], "Приватна каса")
        self.assertTrue(card["is_active"])
        self.assertFalse(card["is_monobank"])

        status, payload = self._admin(
            "/api/admin/update-card",
            method="POST",
            body={
                "card_id": card["id"],
                "bank_name": "А-Банк",
                "card_number": "4321000011112222",
                "holder_name": "Олена",
                "note": "каса 2",
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        status, cards = self._admin("/api/admin/cards")
        updated = [c for c in cards["cards"] if c["id"] == card["id"]][0]
        self.assertEqual(updated["bank_name"], "А-Банк")
        self.assertEqual(updated["card_number"], "4321000011112222")
        self.assertEqual(updated["holder_name"], "Олена")

        status, payload = self._admin("/api/admin/toggle-card", method="POST", body={"card_id": card["id"]})
        self.assertEqual(status, 200, payload)
        status, cards = self._admin("/api/admin/cards")
        toggled = [c for c in cards["cards"] if c["id"] == card["id"]][0]
        self.assertFalse(toggled["is_active"])

        status, payload = self._admin("/api/admin/delete-card", method="POST", body={"card_id": card["id"]})
        self.assertEqual(status, 200, payload)
        status, cards = self._admin("/api/admin/cards")
        self.assertFalse([c for c in cards["cards"] if c["id"] == card["id"]])

    def test_public_checkout_returns_monobank_and_only_enabled_extra_cards(self):
        pumb = self._add_pumb()
        self._admin(
            "/api/admin/add-card",
            method="POST",
            body={"bank_name": "Sense Bank", "card_number": "4444111122223333"},
        )
        status, cards_payload = self._admin("/api/admin/cards")
        sense = [c for c in cards_payload["cards"] if c["bank_name"] == "Sense Bank"][0]
        self._admin("/api/admin/toggle-card", method="POST", body={"card_id": sense["id"]})

        status, payload = _http_json(f"{self.base}/api/payment-cards")
        self.assertEqual(status, 200, payload)
        cards = payload.get("cards") or []
        self.assertGreaterEqual(len(cards), 2)
        self.assertTrue(cards[0]["is_monobank"])
        self.assertFalse(cards[0]["requires_receipt"])
        self.assertEqual(cards[0]["id"], "monobank")
        names = [c["bank_name"] for c in cards]
        self.assertIn("ПУМБ", names)
        self.assertNotIn("Sense Bank", names)
        extra = [c for c in cards if c["bank_name"] == "ПУМБ"][0]
        self.assertTrue(extra["requires_receipt"])
        self.assertEqual(str(extra["id"]), str(pumb["id"]))
        self.assertEqual(extra["holder_name"], "Іван Петренко")

    def test_monobank_submit_order_needs_no_receipt(self):
        status, payload = self._user("/api/submit-order", method="POST", body=self._order_body())
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        order_id = payload["order_id"]
        row = self.main.db_query_one(
            "SELECT payment_bank, receipt_url, status FROM orders WHERE id=?",
            (order_id,),
        )
        self.assertIsNotNone(row)
        self.assertEqual(row[2], "pending")
        self.assertFalse(row[1])

        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(payment_bank="Monobank", payment_card_id="monobank"),
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)

    def test_extra_bank_requires_receipt_or_link(self):
        card = self._add_pumb()
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(payment_bank="ПУМБ", payment_card_id=str(card["id"])),
        )
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload.get("ok"))
        self.assertIn("квитанц", (payload.get("error") or "").lower())

    def test_extra_bank_rejects_invalid_receipt_link(self):
        card = self._add_pumb()
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_url="javascript:alert(1)",
            ),
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("http", (payload.get("error") or "").lower())

        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_url="ftp://example.com/check",
            ),
        )
        self.assertEqual(status, 400, payload)

    def test_extra_bank_rejects_disabled_card(self):
        card = self._add_pumb()
        self._admin("/api/admin/toggle-card", method="POST", body={"card_id": card["id"]})
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_url="https://example.com/receipt/1",
            ),
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("вимкнено", payload.get("error") or "")

    def test_extra_bank_accepts_receipt_link_only(self):
        card = self._add_pumb()
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_url="https://example.com/receipt/pumb",
            ),
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        row = self.main.db_query_one(
            "SELECT payment_bank, payment_card_label, receipt_url FROM orders WHERE id=?",
            (payload["order_id"],),
        )
        self.assertEqual(row[0], "ПУМБ")
        self.assertEqual(row[1], "ПУМБ")
        self.assertEqual(row[2], "https://example.com/receipt/pumb")

    def test_extra_bank_accepts_screenshot_only_and_both(self):
        card = self._add_pumb()
        status, uploaded = _http_multipart(
            f"{self.base}/api/upload-receipt",
            fields={},
            files={"receipt_image": ("receipt.png", "image/png", PNG_BYTES)},
            headers={"X-Telegram-Init-Data": _signed_init_data(USER_ID)},
        )
        self.assertEqual(status, 200, uploaded)
        self.assertTrue(uploaded.get("receipt_id"), uploaded)

        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_id=uploaded["receipt_id"],
            ),
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)

        status, uploaded2 = self._user(
            "/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(PNG_BYTES).decode("ascii"), "receipt_mime": "image/png"},
        )
        self.assertEqual(status, 200, uploaded2)
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_id=uploaded2["receipt_id"],
                receipt_url="https://example.com/receipt/both",
            ),
        )
        self.assertEqual(status, 200, payload)
        row = self.main.db_query_one(
            "SELECT receipt_url, receipt_id FROM orders WHERE id=?",
            (payload["order_id"],),
        )
        self.assertEqual(row[0], "https://example.com/receipt/both")
        self.assertEqual(row[1], uploaded2["receipt_id"])

    def test_admin_notification_includes_bank_link_and_photo(self):
        card = self._add_pumb()
        status, uploaded = self._user(
            "/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(PNG_BYTES).decode("ascii")},
        )
        self.assertEqual(status, 200, uploaded)
        type(self).tg_calls = []
        status, payload = self._user(
            "/api/submit-order",
            method="POST",
            body=self._order_body(
                payment_card_id=str(card["id"]),
                receipt_id=uploaded["receipt_id"],
                receipt_url="https://example.com/receipt/admin",
            ),
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(self.tg_calls, "admin telegram notify was not called")
        photo_calls = [c for c in self.tg_calls if c["method"] == "sendPhoto"]
        self.assertTrue(photo_calls, self.tg_calls)
        photo = photo_calls[0]
        caption = photo["fields"].get("caption") or photo["fields"].get("text") or ""
        self.assertIn("ПУМБ", caption)
        self.assertIn("https://example.com/receipt/admin", caption)
        self.assertIn("ok_", photo["fields"].get("reply_markup") or "")
        self.assertIn("no_", photo["fields"].get("reply_markup") or "")
        self.assertTrue(photo["files"].get("photo", {}).get("data"))

        status, orders = self._admin("/api/admin/search-orders?status=pending&limit=50")
        self.assertEqual(status, 200, orders)
        match = [o for o in orders.get("orders") or [] if o.get("id") == payload["order_id"]]
        self.assertTrue(match, orders)
        self.assertEqual(match[0].get("payment_bank"), "ПУМБ")
        self.assertEqual(match[0].get("receipt_url"), "https://example.com/receipt/admin")

    def test_receipt_upload_rejects_non_image_and_requires_auth(self):
        status, payload = _http_json(
            f"{self.base}/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(PNG_BYTES).decode("ascii")},
        )
        self.assertIn(status, (401, 403), payload)

        status, payload = self._user(
            "/api/upload-receipt",
            method="POST",
            body={"receipt_image": base64.b64encode(b"not-an-image").decode("ascii")},
        )
        self.assertEqual(status, 400, payload)

    def test_miniapp_contains_receipt_and_multibank_ui(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("payReceiptBlock", html)
        self.assertIn("Підтвердження оплати", html)
        self.assertIn("/api/upload-receipt", html)
        self.assertIn("payment_card_id", html)
        self.assertIn("Додати картку іншого банку", html)
        self.assertIn("applyDonePayUi", html)
        self.assertNotIn("/api/verify-payment", html.split("function submitOrder")[1].split("async function verifyPaymentFromMiniApp")[0])


if __name__ == "__main__":
    unittest.main()
