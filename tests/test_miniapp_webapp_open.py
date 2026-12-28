import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP_DB_DIR = tempfile.mkdtemp(prefix="nezuko-webapp-open-")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("DB_PATH", os.path.join(_TMP_DB_DIR, "test.db"))
os.environ.pop("DATABASE_URL", None)

import main

ROOT = Path(__file__).resolve().parent.parent


class _DummyHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.headers[k.lower()] = v

    def end_headers(self):
        pass


class TestMiniAppWebAppOpen(unittest.TestCase):
    def test_html_response_disables_caching_and_allows_telegram_frames(self):
        handler = _DummyHandler()
        main._html_response(handler, "<html><body>ok</body></html>")
        self.assertEqual(handler.status, 200)
        cc = handler.headers.get("cache-control", "")
        self.assertIn("no-store", cc)
        self.assertIn("no-cache", cc)
        self.assertIn("must-revalidate", cc)
        self.assertEqual(handler.headers.get("pragma"), "no-cache")
        self.assertEqual(handler.headers.get("expires"), "0")
        self.assertNotIn("x-frame-options", handler.headers)
        csp = handler.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors", csp)
        self.assertIn("https://web.telegram.org", csp)
        self.assertIn("https://*.telegram.org", csp)

    def test_get_miniapp_url_includes_version_and_normalizes_domain(self):
        ver = main._get_miniapp_version()
        self.assertRegex(ver, r"^[0-9a-f]{8}$")
        with mock.patch.dict(os.environ, {"WEBAPP_URL": "", "BOT_DOMAIN": "https://my-telegram-bot-eu.onrender.com/"}, clear=False):
            url = main.get_miniapp_url()
        self.assertEqual(url, f"https://my-telegram-bot-eu.onrender.com/app?v={ver}")

    def test_get_miniapp_url_preserves_existing_query_params(self):
        ver = main._get_miniapp_version()
        with mock.patch.dict(os.environ, {"WEBAPP_URL": "https://example.test/app?foo=bar"}, clear=False):
            url = main.get_miniapp_url()
        self.assertEqual(url, f"https://example.test/app?foo=bar&v={ver}")

    def test_miniapp_has_splash_failsafe_and_safe_session_storage(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn('<script id="splash-failsafe">', html)
        self.assertIn("function _safeSessionGet(", html)
        for line in html.splitlines():
            if "sessionStorage." in line:
                self.assertIn("try {", line, f"Unguarded sessionStorage access: {line.strip()}")


if __name__ == "__main__":
    unittest.main()
