#!/usr/bin/env python3
"""Admin DMs by numeric ID or Telegram @username."""
from __future__ import annotations

import asyncio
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
MSG_USER = 881201
OLDER_USER = 881202
PROFILE_ONLY_USER = 881203
BLOCKED_MSG_USER = 881210


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "MsgUser", "username": "vasya"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEmsguser",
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


class _DummyUser:
    def __init__(self, uid):
        self.id = uid
        self.username = "adminowner"


class _DummyMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **_kwargs):
        self.replies.append(text)
        return self


class _DummyUpdate:
    def __init__(self, uid):
        self.effective_user = _DummyUser(uid)
        self.message = _DummyMessage()


class _DummyContext:
    def __init__(self, args):
        self.args = args


class MessageUsernameTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    token = None
    sent = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-message-username-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            if chat_id == BLOCKED_MSG_USER:
                return False, "blocked", "bot was blocked"
            return True, "sent", ""

        growth_mod.configure(telegram_sender=fake_sender)
        cls._seed()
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

    @classmethod
    def _seed(cls):
        m = cls.main
        m.db_exec("DELETE FROM tickets WHERE user_id IN (?,?,?)", (MSG_USER, OLDER_USER, PROFILE_ONLY_USER))
        m.db_exec("DELETE FROM orders WHERE chat_id IN (?,?)", (MSG_USER, OLDER_USER))
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (MSG_USER, "2026-01-01", "2026-12-24 12:00", 2, "2026-12-24"),
        )
        m.update_user_profile(MSG_USER, username="vasya")
        m.db_exec(
            "INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (MSG_USER, MSG_USER, "@VaSyA", "other", "help", "open", "2026-12-20 10:00"),
        )
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("UNAMEOLD1", "vasya", "60 UC", "done", OLDER_USER, "51230001", "2026-11-01 10:00", "40"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (PROFILE_ONLY_USER, "2026-02-01", "2026-12-23 09:00", 1, "2026-12-23"),
        )
        m.update_user_profile(PROFILE_ONLY_USER, username="profiletag")

    def setUp(self):
        self.sent.clear()
        self.main.update_user_profile(MSG_USER, username="vasya")

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def _run_msg(self, args, uid=OWNER_ID):
        update = _DummyUpdate(uid)
        context = _DummyContext(args)
        asyncio.run(self.main.msg_command(update, context))
        return update.message.replies

    def test_resolver_numeric_id(self):
        self.assertEqual(self.main.resolve_message_target("123456789"), 123456789)
        self.assertEqual(self.main.resolve_message_target(MSG_USER), MSG_USER)
        self.assertEqual(self.main.resolve_message_target(str(MSG_USER)), MSG_USER)

    def test_resolver_username_variants(self):
        self.assertEqual(self.main.resolve_message_target("@vasya"), MSG_USER)
        self.assertEqual(self.main.resolve_message_target("vasya"), MSG_USER)
        self.assertEqual(self.main.resolve_message_target("@VaSyA"), MSG_USER)
        self.assertEqual(self.main.resolve_message_target("  @vAsYa  "), MSG_USER)
        self.assertEqual(self.main.resolve_message_target("@profiletag"), PROFILE_ONLY_USER)

    def test_resolver_prefers_most_recent_username_match(self):
        self.assertEqual(self.main.resolve_message_target("vasya"), MSG_USER)
        self.assertNotEqual(MSG_USER, OLDER_USER)

    def test_resolver_unknown_username(self):
        self.assertEqual(self.main.resolve_message_target("@nobody"), 0)
        self.assertEqual(self.main.resolve_message_target("nobody"), 0)

    def test_start_profile_update_keeps_username_fresh(self):
        self.main.update_user_profile(MSG_USER, username="VasyaNew")
        self.assertEqual(self.main.resolve_message_target("@vasyanew"), MSG_USER)
        row = self.main.db_query_one("SELECT username FROM user_profile WHERE user_id=?", (MSG_USER,))
        self.assertEqual((row[0] or "").lower(), "vasyanew")
        self.main.update_user_profile(MSG_USER, username="vasya")

    def test_admin_message_user_by_numeric_id(self):
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"user_id": MSG_USER, "text": "Привіт по ID"},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("user_id"), MSG_USER)
        msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
        self.assertEqual(len(msgs), 1, self.sent)
        self.assertIn("Привіт по ID", msgs[0]["text"])
        buttons = [btn for row in (msgs[0].get("markup") or {}).get("inline_keyboard") or [] for btn in row]
        self.assertTrue(any(btn.get("url") == "https://t.me/Manager_Nezuko" for btn in buttons), buttons)
        self.assertTrue(any(btn.get("text") == "💬 Написати менеджеру" for btn in buttons), buttons)

    def test_admin_message_user_by_username_fields(self):
        cases = (
            {"target": "@vasya", "text": "через target"},
            {"username": "vasya", "text": "через username"},
            {"user_id": "@VaSyA", "text": "через mixed-case user_id"},
        )
        for body in cases:
            self.sent.clear()
            status, payload = self._admin("/api/admin/message-user", method="POST", body=body)
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload.get("ok"), payload)
            self.assertEqual(payload.get("user_id"), MSG_USER)
            msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
            self.assertEqual(len(msgs), 1, self.sent)
            self.assertIn(body["text"], msgs[0]["text"])

    def test_admin_message_user_unknown_username(self):
        status, payload = self._admin(
            "/api/admin/message-user",
            method="POST",
            body={"target": "@nobody", "text": "Привіт"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        self.assertIn("Користувача @nobody не знайдено в базі бота", payload.get("error") or "")
        self.assertFalse(self.sent)

    def test_msg_command_usage_mentions_username(self):
        replies = self._run_msg(["@vasya"])
        self.assertTrue(replies)
        self.assertIn("/msg @username текст", replies[0])
        self.assertIn("/msg user_id текст", replies[0])

    def test_msg_command_by_id_and_username(self):
        replies = self._run_msg([str(MSG_USER), "текст", "по", "id"])
        self.assertTrue(replies)
        self.assertIn("надіслано", replies[0])
        self.assertIn(str(MSG_USER), replies[0])
        self.assertIn("@vasya", replies[0])
        msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
        self.assertEqual(len(msgs), 1, self.sent)
        buttons = [btn for row in (msgs[0].get("markup") or {}).get("inline_keyboard") or [] for btn in row]
        self.assertTrue(any(btn.get("text") == "💬 Написати менеджеру" for btn in buttons), buttons)

        self.sent.clear()
        replies = self._run_msg(["@VaSyA", "текст", "по", "тегу"])
        self.assertTrue(replies)
        self.assertIn("@vasya", replies[0].lower())
        self.assertIn(str(MSG_USER), replies[0])
        msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
        self.assertEqual(len(msgs), 1, self.sent)
        self.assertIn("текст по тегу", msgs[0]["text"])

        self.sent.clear()
        replies = self._run_msg(["vasya", "без", "собачки"])
        self.assertTrue(replies)
        self.assertIn("надіслано", replies[0])
        msgs = [item for item in self.sent if item["chat_id"] == MSG_USER]
        self.assertEqual(len(msgs), 1, self.sent)

    def test_msg_command_unknown_username(self):
        replies = self._run_msg(["@nobody", "привіт"])
        self.assertEqual(
            replies,
            ["❌ Користувача @nobody не знайдено в базі бота. Вкажи числовий ID або попроси користувача написати боту /start."],
        )
        self.assertFalse(self.sent)

    def test_public_profile_finds_username_without_orders(self):
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (PROFILE_ONLY_USER,))
        self.main.update_user_profile(PROFILE_ONLY_USER, username="SomeTag")
        row = self.main.db_query_one(
            "SELECT username FROM known_users WHERE user_id=?",
            (PROFILE_ONLY_USER,),
        )
        self.assertTrue(row)
        self.assertEqual((row[0] or "").lower(), "sometag")
        try:
            # Without signed initData the profile is still found, but order counts are hidden.
            status, payload = _http_json(
                f"{self.base}/api/public-profile?username=@SomeTag"
            )
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload.get("ok"), payload)
            self.assertEqual(payload.get("user_id"), PROFILE_ONLY_USER)
            self.assertEqual(str(payload.get("username") or "").lstrip("@").lower(), "sometag")
            self.assertNotIn("total_orders", payload)
            # With valid signed initData the order count is returned.
            status_auth, payload_auth = _http_json(
                f"{self.base}/api/public-profile?username=@SomeTag",
                headers={"X-Telegram-Init-Data": _signed_init_data(PROFILE_ONLY_USER)},
            )
            self.assertEqual(status_auth, 200, payload_auth)
            self.assertEqual(payload_auth.get("user_id"), PROFILE_ONLY_USER)
            self.assertEqual(payload_auth.get("total_orders"), 0)
            status_case, payload_case = _http_json(
                f"{self.base}/api/public-profile?username=sOmEtAg"
            )
            self.assertEqual(status_case, 200, payload_case)
            self.assertEqual(payload_case.get("user_id"), PROFILE_ONLY_USER)
        finally:
            # Always restore, so later tests (test_resolver_username_variants) still find @profiletag.
            self.main.update_user_profile(PROFILE_ONLY_USER, username="profiletag")

    def test_miniapp_admin_dm_accepts_username_placeholder(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn('placeholder="ID або @username"', html)
        self.assertIn("sendAdminDirectMessage", html)
        self.assertIn("/api/admin/message-user", html)


if __name__ == "__main__":
    unittest.main()
