#!/usr/bin/env python3
"""Time-of-day Nezuko scenes follow Kyiv time in the Mini App; bot /start stays text-only."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCENES = {
    "morning": "nezuko_bg_morning.jpg",
    "day": "nezuko_bg_day.jpg",
    "evening": "nezuko_bg_evening.jpg",
    "night": "nezuko_bg_night.jpg",
}


def _extract_helper(html: str) -> str:
    match = re.search(
        r"<script>\s*\(function \(\) \{\s*var SCENES = \{[\s\S]*?window\.applyNezukoTimeScene = applyNezukoTimeScene;[\s\S]*?\}\)\(\);\s*</script>",
        html,
    )
    if not match:
        raise AssertionError("time-of-day helper script not found")
    return match.group(0).replace("<script>", "", 1).replace("</script>", "", 1)


class NezukoTimeSceneTests(unittest.TestCase):
    server = None
    thread = None
    base = None

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKENFORSECURITYTESTS")
        os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password")
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-time-scene-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod

        cls.main = main_mod
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        cls.html = (ROOT / "miniapp.html").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def test_scene_files_exist_and_are_served(self):
        for scene, filename in SCENES.items():
            path = ROOT / "attached_assets" / filename
            self.assertTrue(path.is_file(), filename)
            self.assertGreater(path.stat().st_size, 1000, filename)
            with urllib.request.urlopen(self.base + "/" + filename, timeout=8) as resp:
                self.assertEqual(resp.status, 200, filename)
                self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg", filename)
                body = resp.read()
            self.assertEqual(body[:2], b"\xff\xd8", filename)
            self.assertEqual(len(body), path.stat().st_size, scene)

    def test_miniapp_maps_all_four_windows_and_updates_both_images(self):
        html = self.html
        self.assertIn("function getNezukoTimeScene(hour)", html)
        self.assertIn("h >= 6 && h < 12", html)
        self.assertIn("h >= 12 && h < 18", html)
        self.assertIn("h >= 18 && h < 23", html)
        self.assertIn('return "night"', html)
        self.assertIn('getElementById("splash-nezuko")', html)
        self.assertIn('getElementById("nezuko-bg")', html)
        self.assertIn('"/nezuko_bg.png"', html)
        self.assertIn("onerror", html)
        self.assertIn("5 * 60 * 1000", html)
        self.assertIn("opacity:0.30", html)
        splash_at = html.find('id="splash-nezuko"')
        bg_at = html.find('id="nezuko-bg"')
        helper_at = html.find("function getNezukoTimeScene")
        self.assertGreater(splash_at, 0)
        self.assertGreater(bg_at, splash_at)
        self.assertGreater(helper_at, bg_at)

    def test_miniapp_uses_kyiv_time_with_safe_fallback(self):
        html = self.html
        self.assertIn("Europe/Kyiv", html)
        self.assertIn("Europe/Kiev", html)
        self.assertIn("Intl.DateTimeFormat", html)
        self.assertIn("new Date().getHours()", html)
        helper = _extract_helper(html)
        script = helper + r'''
const checks = [];
function expect(hour, scene) {
  const got = window.getNezukoTimeScene(hour);
  if (got !== scene) throw new Error("hour " + hour + " => " + got + ", expected " + scene);
}
for (const h of [6,7,8,9,10,11]) expect(h, "morning");
for (const h of [12,13,14,15,16,17]) expect(h, "day");
for (const h of [18,19,20,21,22]) expect(h, "evening");
for (const h of [23,0,1,2,3,4,5]) expect(h, "night");

const RealDTF = Intl.DateTimeFormat;
const seen = [];
Intl.DateTimeFormat = function(locale, options) {
  seen.push(options && options.timeZone);
  if (options && options.timeZone === "Europe/Kyiv") {
    return { formatToParts: function() { return [{ type: "hour", value: "08" }]; } };
  }
  throw new Error("unexpected zone " + (options && options.timeZone));
};
Intl.DateTimeFormat.prototype = RealDTF.prototype;
if (window.getNezukoKyivHour() !== 8) throw new Error("Kyiv hour not used");
if (window.getNezukoTimeScene() !== "morning") throw new Error("scene should follow Kyiv hour");

seen.length = 0;
Intl.DateTimeFormat = function(locale, options) {
  seen.push(options && options.timeZone);
  if (options && options.timeZone === "Europe/Kyiv") throw new RangeError("unsupported");
  if (options && options.timeZone === "Europe/Kiev") {
    return { formatToParts: function() { return [{ type: "hour", value: "21" }]; } };
  }
  throw new Error("unexpected zone");
};
if (window.getNezukoKyivHour() !== 21) throw new Error("Europe/Kiev fallback failed");
if (seen[0] !== "Europe/Kyiv" || seen[1] !== "Europe/Kiev") throw new Error("zone order " + seen.join(","));

Intl.DateTimeFormat = function() { throw new RangeError("no tz"); };
const localHour = new Date().getHours();
if (window.getNezukoKyivHour() !== localHour) throw new Error("local fallback failed");
console.log("ok");
'''
        # The helper expects document. Provide a tiny stub.
        stub = '''
var document = {
  getElementById: function() { return { src: "/nezuko_bg.png", getAttribute: function(k) { return this.src; }, set src(v) {}, onerror: null }; }
};
var window = {};
var setInterval = function() { return 0; };
'''
        proc = subprocess.run(
            ["node", "-e", stub + script],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("ok", proc.stdout)

    def test_bot_scene_follows_kyiv_hour_windows(self):
        main = self.main
        cases = {
            6: "morning", 11: "morning",
            12: "day", 17: "day",
            18: "evening", 22: "evening",
            23: "night", 0: "night", 5: "night",
        }
        for hour, scene in cases.items():
            self.assertEqual(main.nezuko_time_scene(hour), scene, hour)
            path = Path(main.nezuko_time_scene_path(hour))
            self.assertEqual(path.name, SCENES[scene])
            self.assertTrue(path.is_file())

    def test_bot_kyiv_timezone_not_server_local(self):
        main = self.main
        # 04:30 UTC on 28 Dec 2026 is 06:30 in Kyiv (UTC+2) -> morning.
        winter_morning = datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc)
        self.assertEqual(main._kyiv_now(winter_morning).hour, 6)
        self.assertEqual(main.nezuko_time_scene(main._kyiv_now(winter_morning).hour), "morning")
        # 21:30 UTC is 23:30 in Kyiv -> night.
        winter_night = datetime(2026, 12, 28, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(main._kyiv_now(winter_night).hour, 23)
        self.assertEqual(main.nezuko_time_scene(main._kyiv_now(winter_night).hour), "night")
        # Summer: 09:30 UTC on 1 Jul 2026 is 12:30 in Kyiv (UTC+3) -> day.
        summer_day = datetime(2026, 7, 1, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(main._kyiv_now(summer_day).hour, 12)
        self.assertEqual(main.nezuko_time_scene(main._kyiv_now(summer_day).hour), "day")

    def test_start_does_not_send_nezuko_photo(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start_fn = source.split("async def start(", 1)[1].split("async def achievements_command", 1)[0]
        self.assertNotIn("reply_photo", start_fn)
        self.assertNotIn("send_photo", start_fn)
        self.assertNotIn("nezuko_time_scene", start_fn)
        self.assertNotIn("nezuko_bg_", start_fn)
        # /start still sends the same two text messages as before the scenes were added.
        self.assertIn("reply_text(hello", start_fn)
        self.assertIn('reply_text(i18n.t(lang, "start_choose")', start_fn)
        self.assertEqual(start_fn.count("reply_text("), 2)

    def test_start_handler_replies_with_text_only(self):
        import asyncio
        from unittest import mock

        main = self.main
        uid = 990000043
        message = mock.Mock()
        message.reply_text = mock.AsyncMock()
        message.reply_photo = mock.AsyncMock()
        update = mock.Mock()
        update.effective_user = mock.Mock(id=uid, username="scene_test")
        update.message = message
        context = mock.Mock()
        context.args = []
        asyncio.run(main.start(update, context))
        message.reply_photo.assert_not_called()
        self.assertEqual(message.reply_text.await_count, 2)
        first_text = message.reply_text.await_args_list[0].args[0]
        self.assertIn("Nezuko UC Shop", first_text)


if __name__ == "__main__":
    unittest.main()
