#!/usr/bin/env python3
"""Telegram Stars and Premium PNG icons in the Mini App shop."""
from __future__ import annotations

import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
ICON_FILES = ("tg_stars.png", "tg_premium.png")


def _http_get(url):
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class TelegramCategoryIconTests(unittest.TestCase):
    server = None
    thread = None
    base = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-tg-category-icon-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod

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

    def test_png_files_exist_and_are_valid_rgba(self):
        for fname in ICON_FILES:
            path = ROOT / "attached_assets" / fname
            self.assertTrue(path.exists(), fname)
            self.assertGreater(path.stat().st_size, 50, fname)
            with Image.open(path) as im:
                self.assertEqual(im.format, "PNG", fname)
                self.assertEqual(im.mode, "RGBA", fname)
                self.assertEqual(im.size, (512, 512), fname)
                self.assertEqual(im.getchannel("A").getextrema()[0], 0, fname)

    def test_png_files_are_served_as_image_png(self):
        for fname in ICON_FILES:
            status, headers, body = _http_get(f"{self.base}/{fname}")
            self.assertEqual(status, 200, fname)
            content_type = (headers.get("Content-Type") or headers.get("Content-type") or "").split(";")[0].strip()
            self.assertEqual(content_type, "image/png", fname)
            self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"), fname)
            disk = (ROOT / "attached_assets" / fname).read_bytes()
            self.assertEqual(body, disk, fname)

            status_q, headers_q, body_q = _http_get(f"{self.base}/{fname}?v=1")
            self.assertEqual(status_q, 200, fname)
            content_type_q = (headers_q.get("Content-Type") or headers_q.get("Content-type") or "").split(";")[0].strip()
            self.assertEqual(content_type_q, "image/png", fname)
            self.assertEqual(body_q, disk, fname)

    def test_miniapp_references_telegram_png_icons(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("/tg_stars.png", html)
        self.assertIn("/tg_premium.png", html)
        self.assertIn("Зірки Telegram", html)
        self.assertIn("Telegram Premium", html)
        self.assertIn("object-fit:contain", html.replace(" ", ""))
        self.assertIn('src="/tg_stars.png"', html)
        self.assertIn('src="/tg_premium.png"', html)
        self.assertIn("showTgShop('stars')", html)
        self.assertIn("showTgShop('premium')", html)
        self.assertIn("packName = `⭐ ${amt} Зірок Telegram`", html)
        self.assertIn("startapp", html)


if __name__ == "__main__":
    unittest.main()
