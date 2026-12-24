#!/usr/bin/env python3
"""Admin push broadcasts: auth, audience, presets, test send, and history."""
from __future__ import annotations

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

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
USER_A = 770001
USER_B = 770002
USER_DUP = 770003
BANNED_USER = 770004
TICKET_ONLY = 770005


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


class RoyalPassPushTests(unittest.TestCase):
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
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["GROWTH_SYNC_BROADCAST"] = "1"
        os.environ["DATA_DIR"] = "/tmp/nezuko-royal-pass-push-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            if chat_id == USER_B:
                return False, "blocked", "bot was blocked"
            if chat_id == USER_DUP:
                return False, "failed", "timeout"
            return True, "sent", ""

        growth_mod.configure(telegram_sender=fake_sender, owner_id=OWNER_ID)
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
        for uid in (USER_A, USER_B, USER_DUP, BANNED_USER, TICKET_ONLY, 0, -5):
            m.db_exec("DELETE FROM user_profile WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM tickets WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM user_points WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM banned_users WHERE user_id=?", (uid,))
            m.db_exec("DELETE FROM orders WHERE chat_id=?", (uid,))
        m.db_exec("DELETE FROM orders WHERE id=?", ("PUSHORD1",))
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (USER_A, "2026-01-01", "2026-12-24", 1, "2026-12-24"),
        )
        m.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("PUSHORD1", "usera", "60 UC", "done", USER_A, "51230001", "2026-12-01 10:00", "40"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (USER_B, "2026-01-02", "2026-12-24", 1, "2026-12-24"),
        )
        m.db_exec(
            "INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (USER_DUP, USER_DUP, "dupuser", "other", "help", "open", "2026-12-24 11:00"),
        )
        m.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (USER_DUP, 5))
        m.db_exec(
            "INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (TICKET_ONLY, TICKET_ONLY, "ticketpush", "other", "help", "open", "2026-12-24 11:00"),
        )
        m.db_exec(
            "INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
            (BANNED_USER, "test", "2026-12-24 11:00"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (BANNED_USER, "2026-01-03", "2026-12-24", 1, "2026-12-24"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (0, "2026-01-01", "2026-12-24", 1, "2026-12-24"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (-5, "2026-01-01", "2026-12-24", 1, "2026-12-24"),
        )

    def _admin(self, path, method="GET", body=None, token=None):
        headers = {}
        if token is not False:
            headers["X-Admin-Token"] = self.token if token is None else token
        return _http_json(f"{self.base}{path}", method=method, body=body, headers=headers)

    def test_admin_push_endpoints_require_token(self):
        for path, method, body in (
            ("/api/admin/push/presets", "GET", None),
            ("/api/admin/push/audience", "GET", None),
            ("/api/admin/push/history", "GET", None),
            ("/api/admin/push/test", "POST", {"message": "hi"}),
            ("/api/admin/push/send", "POST", {"message": "hi", "confirm": True}),
        ):
            status, payload = _http_json(f"{self.base}{path}", method=method, body=body)
            self.assertIn(status, (401, 403), path)
            self.assertFalse(payload.get("ok"), payload)
            status, payload = self._admin(path, method=method, body=body, token="not-a-real-token")
            self.assertIn(status, (401, 403), path)
            self.assertFalse(payload.get("ok"), payload)

    def test_audience_deduplicates_and_excludes_banned(self):
        status, payload = self._admin("/api/admin/push/audience")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        ids = self.growth.collect_audience_ids()
        self.assertIn(USER_A, ids)
        self.assertIn(USER_B, ids)
        self.assertIn(USER_DUP, ids)
        self.assertIn(TICKET_ONLY, ids)
        self.assertNotIn(BANNED_USER, ids)
        self.assertNotIn(0, ids)
        self.assertNotIn(-5, ids)
        self.assertEqual(payload.get("count"), len(ids))
        self.assertEqual(len(ids), len(set(ids)))

    def test_presets_and_test_send(self):
        status, payload = self._admin("/api/admin/push/presets")
        self.assertEqual(status, 200)
        titles = [p["title"] for p in payload.get("presets") or []]
        self.assertIn("Новий Royal Pass", titles)
        self.assertIn("Новий івент / скіни PUBG", titles)
        self.assertIn("Акція / бонуси на UC", titles)
        self.assertIn("Telegram Stars / Premium", titles)
        self.assertIn("Свій текст", titles)
        self.sent.clear()
        status, payload = self._admin(
            "/api/admin/push/test",
            method="POST",
            body={"message": "Тест Royal Pass", "attach_shop_button": True},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("chat_id"), OWNER_ID)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["chat_id"], OWNER_ID)
        self.assertEqual(self.sent[0]["text"], "Тест Royal Pass")

    def test_broadcast_counts_and_history(self):
        self.sent.clear()
        status, payload = self._admin(
            "/api/admin/push/send",
            method="POST",
            body={"message": "Пуш для всіх", "confirm": True, "attach_shop_button": False, "preset": "royal_pass", "wait": True},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertGreaterEqual(payload.get("total", 0), 4)
        self.assertGreaterEqual(payload.get("sent", 0), 1)
        self.assertGreaterEqual(payload.get("blocked", 0), 1)
        self.assertGreaterEqual(payload.get("failed", 0), 1)
        status, history = self._admin("/api/admin/push/history")
        self.assertEqual(status, 200)
        rows = history.get("history") or []
        self.assertTrue(rows)
        self.assertEqual(rows[0]["message"], "Пуш для всіх")
        self.assertEqual(rows[0]["blocked"], payload.get("blocked"))
        self.assertEqual(rows[0]["failed"], payload.get("failed"))
        self.assertEqual(rows[0]["sent"], payload.get("sent"))

    def test_broadcast_requires_confirm_and_message(self):
        status, payload = self._admin(
            "/api/admin/push/send",
            method="POST",
            body={"message": "без підтвердження"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        status, payload = self._admin(
            "/api/admin/push/test",
            method="POST",
            body={"message": "   "},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))


if __name__ == "__main__":
    unittest.main()
