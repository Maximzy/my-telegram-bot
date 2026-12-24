#!/usr/bin/env python3
"""Targeted security tests for initData validation and admin authentication."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import (  # noqa: E402
    admin_password_matches,
    build_telegram_init_data,
    claimed_user_id,
    user_id_matches_init_data,
    validate_telegram_init_data,
)

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
USER_ID = 424242
OTHER_USER_ID = 999001


def _signed_init_data(user_id: int = USER_ID, auth_date: int | None = None, token: str = BOT_TOKEN) -> str:
    user = json.dumps({"id": user_id, "first_name": "Test", "username": "tester"}, separators=(",", ":"))
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAEtest",
        "user": user,
    }
    return build_telegram_init_data(fields, token)


class InitDataValidationTests(unittest.TestCase):
    def test_valid_signature(self):
        init_data = _signed_init_data()
        result = validate_telegram_init_data(init_data, BOT_TOKEN)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["user_id"], USER_ID)

    def test_invalid_signature(self):
        init_data = _signed_init_data()
        tampered = init_data.replace("tester", "hacker")
        result = validate_telegram_init_data(tampered, BOT_TOKEN)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid signature")

    def test_missing_signature(self):
        result = validate_telegram_init_data("auth_date=1&user=%7B%22id%22%3A1%7D", BOT_TOKEN)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "missing signature")

    def test_missing_init_data(self):
        result = validate_telegram_init_data("", BOT_TOKEN)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "missing initData")

    def test_spoofed_user_id_is_rejected(self):
        self.assertFalse(user_id_matches_init_data(USER_ID, OTHER_USER_ID))
        self.assertTrue(user_id_matches_init_data(USER_ID, USER_ID))
        self.assertTrue(user_id_matches_init_data(USER_ID, 0))
        self.assertEqual(claimed_user_id(params={"user_id": str(OTHER_USER_ID)}), OTHER_USER_ID)

    def test_wrong_bot_token_fails(self):
        init_data = _signed_init_data()
        result = validate_telegram_init_data(init_data, "000:WRONG")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid signature")


class AdminPasswordHelperTests(unittest.TestCase):
    def test_unset_password_never_matches(self):
        self.assertFalse(admin_password_matches("", ""))
        self.assertFalse(admin_password_matches("NezukoAdmin", ""))
        self.assertFalse(admin_password_matches("anything", None))

    def test_configured_password_matches(self):
        self.assertTrue(admin_password_matches(ADMIN_PASSWORD, ADMIN_PASSWORD))
        self.assertFalse(admin_password_matches("wrong", ADMIN_PASSWORD))


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


class LiveServerTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.chdir(ROOT)
        import main as main_mod

        cls.main = main_mod
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def test_user_endpoint_requires_init_data(self):
        status, payload = _http_json(f"{self.base}/api/points?user_id={USER_ID}")
        self.assertEqual(status, 401)
        self.assertFalse(payload.get("ok", True) and "points" in payload)

    def test_user_endpoint_accepts_valid_init_data_header(self):
        status, payload = _http_json(
            f"{self.base}/api/points",
            headers={"X-Telegram-Init-Data": _signed_init_data()},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        self.assertIn("points", payload)

    def test_user_endpoint_rejects_invalid_signature(self):
        bad = _signed_init_data().replace("tester", "hacker")
        status, payload = _http_json(
            f"{self.base}/api/profile",
            headers={"X-Telegram-Init-Data": bad},
        )
        self.assertEqual(status, 401)
        self.assertFalse(payload.get("ok"))

    def test_user_endpoint_rejects_spoofed_user_id(self):
        status, payload = _http_json(
            f"{self.base}/api/orders?user_id={OTHER_USER_ID}",
            headers={"X-Telegram-Init-Data": _signed_init_data(USER_ID)},
        )
        self.assertEqual(status, 401)
        self.assertEqual(payload.get("error"), "user_id mismatch")

    def test_post_user_endpoint_uses_init_data_not_body_user_id(self):
        status, payload = _http_json(
            f"{self.base}/api/cart/add",
            method="POST",
            body={"user_id": OTHER_USER_ID, "pack": "60 UC - 49 грн"},
            headers={"X-Telegram-Init-Data": _signed_init_data(USER_ID)},
        )
        self.assertEqual(status, 401)
        self.assertEqual(payload.get("error"), "user_id mismatch")

    def test_admin_password_query_string_is_rejected(self):
        status, payload = _http_json(f"{self.base}/api/admin/stats?password={ADMIN_PASSWORD}")
        self.assertEqual(status, 403)
        self.assertFalse(payload.get("ok"))

    def test_admin_login_returns_token_and_header_auth_works(self):
        status, payload = _http_json(
            f"{self.base}/api/admin/auth",
            method="POST",
            body={"password": ADMIN_PASSWORD},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        token = payload.get("token")
        self.assertTrue(token)
        self.assertNotEqual(token, ADMIN_PASSWORD)

        status, stats = _http_json(
            f"{self.base}/api/admin/stats",
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(status, 200)
        self.assertTrue(stats.get("ok"))

        status, denied = _http_json(
            f"{self.base}/api/admin/stats",
            headers={"X-Admin-Token": "not-a-real-token"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(denied.get("ok"))

    def test_admin_password_header_is_not_accepted_as_session(self):
        status, payload = _http_json(
            f"{self.base}/api/admin/stats",
            headers={"X-Admin-Token": ADMIN_PASSWORD},
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload.get("ok"))


class UnsetAdminPasswordTests(unittest.TestCase):
    def test_unset_admin_password_login_fails_closed(self):
        env = os.environ.copy()
        env["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        env["ADMIN_PASSWORD"] = ""
        env["DISABLE_BOT"] = "1"
        env["PYTHONPATH"] = str(ROOT)
        script = r"""
import json, os, threading, urllib.request, urllib.error
from http.server import ThreadingHTTPServer
os.chdir(%r)
import main
server = ThreadingHTTPServer(("127.0.0.1", 0), main.PolicyHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
host, port = server.server_address
url = f"http://{host}:{port}/api/admin/auth"

def post(body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")

results = {
    "empty": post({"password": ""}),
    "legacy_default": post({"password": "NezukoAdmin"}),
    "configured_flag": bool(main.ADMIN_PASSWORD),
}
print(json.dumps(results))
server.shutdown()
""" % str(ROOT)
        import subprocess
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(results["configured_flag"])
        self.assertEqual(results["empty"][0], 403)
        self.assertFalse(results["empty"][1].get("ok"))
        self.assertEqual(results["legacy_default"][0], 403)
        self.assertFalse(results["legacy_default"][1].get("ok"))
        self.assertNotIn("NezukoAdmin", json.dumps(results))


if __name__ == "__main__":
    unittest.main()
