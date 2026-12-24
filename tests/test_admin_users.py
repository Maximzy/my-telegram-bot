#!/usr/bin/env python3
"""Admin Mini App flows: user profile, points, bonuses, and related endpoints."""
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
PROFILE_USER = 880001
TICKET_ONLY_USER = 880002
POINTS_USER = 880003


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            payload = json.loads(raw) if raw else {}
            return resp.status, payload, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload, dict(exc.headers)


class AdminUserFlowTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    token = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-admin-users-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod

        cls.main = main_mod
        cls._seed()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        status, payload, _ = _http_json(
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
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (PROFILE_USER, "2026-01-01", "2026-12-24", 2, "2026-12-24"),
        )
        m.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (PROFILE_USER, 40))
        m.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,?,?)",
            (PROFILE_USER, "free_uc_60", 1, 0, "2026-12-24 10:00"),
        )
        try:
            m.db_exec(
                "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, payment_bank) VALUES (?,?,?,?,?,?,?,?,?)",
                ("ADMTESTORDER1", "profileuser", "60 UC", "done", PROFILE_USER, "51230001", "2026-12-01 10:00", "49", "mono"),
            )
        except Exception:
            pass
        m.db_exec(
            "INSERT INTO tickets (user_id, chat_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (TICKET_ONLY_USER, TICKET_ONLY_USER, "ticketonly", "other", "help", "open", "2026-12-24 11:00"),
        )
        m.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (TICKET_ONLY_USER, "2026-02-01", "2026-12-20", 1, "2026-12-20"),
        )
        m.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (TICKET_ONLY_USER, 15))
        m.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,?,?)",
            (TICKET_ONLY_USER, "discount_small_1", 1, 0, "2026-12-24 11:00"),
        )
        m.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_USER, 10))

    def _admin(self, path, method="GET", body=None, token=None):
        headers = {"X-Admin-Token": token if token is not None else self.token}
        return _http_json(f"{self.base}{path}", method=method, body=body, headers=headers)

    def test_user_full_requires_admin_token(self):
        status, payload, _ = _http_json(f"{self.base}/api/admin/user-full?query={PROFILE_USER}")
        self.assertEqual(status, 403)
        self.assertFalse(payload.get("ok"))

    def test_user_full_by_id_returns_points_and_bonuses(self):
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,?,?)",
            (PROFILE_USER, "free_uc_30", 1, 0, "2026-12-24 12:00"),
        )
        status, payload, _ = self._admin(f"/api/admin/user-full?query={PROFILE_USER}")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("user_id"), PROFILE_USER)
        self.assertEqual(payload.get("username"), "profileuser")
        self.assertGreaterEqual(payload.get("points"), 40)
        self.assertTrue(payload.get("orders"))
        self.assertTrue(payload.get("bonuses"))

    def test_user_full_finds_username_from_tickets_without_orders(self):
        status, payload, _ = self._admin("/api/admin/user-full?query=@ticketonly")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("user_id"), TICKET_ONLY_USER)
        self.assertEqual(payload.get("username"), "ticketonly")
        self.assertEqual(payload.get("points"), 15)
        self.assertTrue(payload.get("bonuses"))

    def test_user_by_username_finds_ticket_user(self):
        status, payload, _ = self._admin(
            "/api/admin/user-by-username",
            method="POST",
            body={"username": "ticketonly"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("user_id"), TICKET_ONLY_USER)

    def test_adjust_points_updates_balance(self):
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_USER, 10))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (10, POINTS_USER))
        status, payload, _ = self._admin(
            "/api/admin/adjust-points",
            method="POST",
            body={"user_id": POINTS_USER, "delta": 25},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("new_points"), 35)
        status, profile, _ = self._admin(f"/api/admin/user-full?query={POINTS_USER}")
        self.assertEqual(profile.get("points"), 35)

        status, payload, _ = self._admin(
            "/api/admin/adjust-points",
            method="POST",
            body={"user_id": POINTS_USER, "delta": -5},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload.get("new_points"), 30)

    def test_adjust_points_rejects_invalid_delta_with_json(self):
        status, payload, _ = self._admin(
            "/api/admin/adjust-points",
            method="POST",
            body={"user_id": POINTS_USER, "delta": "abc"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        self.assertIn("error", payload)
        self.assertNotIn("raw", payload)

    def test_delete_bonus_removes_row(self):
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,?,?)",
            (PROFILE_USER, "extra_spin", 1, 0, "2026-12-24 12:30"),
        )
        status, profile, _ = self._admin(f"/api/admin/user-full?query={PROFILE_USER}")
        unused = [b for b in profile.get("bonuses") or [] if not b.get("used")]
        self.assertTrue(unused, profile)
        bonus_id = unused[0]["id"]
        status, payload, _ = self._admin(
            "/api/admin/delete-bonus",
            method="POST",
            body={"bonus_id": bonus_id},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        status, profile, _ = self._admin(f"/api/admin/user-full?query={PROFILE_USER}")
        remaining_ids = [b["id"] for b in profile.get("bonuses") or []]
        self.assertNotIn(bonus_id, remaining_ids)

    def test_delete_bonus_invalid_id_returns_json_error(self):
        status, payload, _ = self._admin(
            "/api/admin/delete-bonus",
            method="POST",
            body={"bonus_id": "xx"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))
        self.assertNotIn("raw", payload)

    def test_admin_carts_endpoint(self):
        status, payload, _ = self._admin("/api/admin/carts")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"), payload)
        self.assertIn("items", payload)

    def test_unknown_admin_api_returns_json_404(self):
        status, payload, _ = self._admin("/api/admin/does-not-exist")
        self.assertEqual(status, 404)
        self.assertFalse(payload.get("ok"))
        self.assertIn("error", payload)

    def test_cors_allows_request_host_origin(self):
        status, payload, headers = self._admin(
            "/api/admin/stats",
        )
        self.assertEqual(status, 200)
        req_headers = {
            "X-Admin-Token": self.token,
            "Origin": self.base,
        }
        status, payload, headers = _http_json(
            f"{self.base}/api/admin/stats",
            headers=req_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.base)


if __name__ == "__main__":
    unittest.main()
