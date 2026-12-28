#!/usr/bin/env python3
"""Repeat-order button in Mini App order history (PUBG UC, Telegram Stars, Telegram Premium)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "miniapp.html").read_text(encoding="utf-8")
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")


def _i18n_block(lang_index: int) -> str:
    # I18N has uk, ru, en in order; split on repeat_order occurrences is enough for key lookup.
    return HTML


def _fn(name: str) -> str:
    m = re.search(r"\n(?:async )?function " + re.escape(name) + r"\(", HTML)
    if not m:
        raise AssertionError("missing function " + name)
    start = m.start() + 1
    nxt = re.search(r"\n(?:async )?function \w+\(", HTML[start + 10:])
    end = start + 10 + nxt.start() if nxt else len(HTML)
    return HTML[start:end]


class RepeatOrderBackendTests(unittest.TestCase):
    def test_all_orders_returns_fields_needed_to_repeat(self):
        idx = MAIN.find('if path == "/api/all-orders":')
        self.assertGreater(idx, 0)
        block = MAIN[idx: idx + 1200]
        for field in ("pack", "player_id", "player_nick", "status"):
            self.assertIn(field, block)
        self.assertIn("WHERE chat_id=?", block)


class RepeatOrderFrontendTests(unittest.TestCase):
    def test_history_renders_repeat_button(self):
        body = _fn("loadOrders")
        self.assertIn("ordersHistoryCache = orders.slice()", body)
        self.assertIn("repeatHistoryButtonHtml(o)", body)

    def test_localized_uk_ru_en(self):
        self.assertIn('"repeat_history_btn": "🔁 Повторити замовлення"', HTML)
        self.assertIn('"repeat_history_btn": "🔁 Повторить заказ"', HTML)
        self.assertIn('"repeat_history_btn": "🔁 Repeat order"', HTML)
        for key in ("repeat_history_prefilled", "repeat_history_unavailable"):
            self.assertEqual(HTML.count('"' + key + '":'), 3, key)
        self.assertIn('data-i18n="repeat_history_btn"', HTML)

    def test_visibility_guard_present(self):
        allowed = _fn("repeatHistoryAllowed")
        self.assertIn("svcVisible(repeatHistoryServiceKey(kind))", allowed)
        click = _fn("repeatHistoryOrder")
        self.assertIn("svcVisible(repeatHistoryServiceKey(kind))", click)
        vis = _fn("applyShopVisibility")
        self.assertIn(".repeat-order-btn", vis)
        self.assertIn("svcVisible(svc)", vis)

    def test_never_auto_charges(self):
        click = _fn("repeatHistoryOrder")
        for forbidden in ("submit-order", "submit-tg-order", "submitOrder(", "submitTgOrder(", "cart/add"):
            self.assertNotIn(forbidden, click)
        self.assertIn("repeat_history_prefilled", click)
        self.assertIn("openShopTabForRepeat", click)

    def test_tdz_safe_declarations(self):
        block_start = HTML.find("// ─── REPEAT ORDER FROM HISTORY")
        block = HTML[block_start: HTML.find("// ─── BUYER UX: saved IDs", block_start)]
        self.assertIn("var ordersHistoryCache = [];", block)
        self.assertNotRegex(block, r"\b(let|const)\s+ordersHistoryCache")

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_behaviour_in_node(self):
        fns = "\n".join(_fn(n) for n in (
            "repeatHistoryStarsCount", "repeatHistoryKind", "repeatHistoryServiceKey",
            "repeatHistoryUcPackKey", "repeatHistoryAllowed", "repeatHistoryButtonHtml",
            "repeatHistoryPremiumPack", "repeatHistoryOrder",
        ))
        script = r'''
var prices = {"60 UC - 40 грн": 40, "325 UC - 195 грн": 195};
var serviceVisibility = {};
function svcVisible(key) { return !key || serviceVisibility[key] !== false; }
function serviceKeyForPack(p) { var s = String(p || ''); if (/бонус/.test(s)) return 'bonus'; if (/\d+\s*UC/.test(s)) return 'uc'; return ''; }
function svcUnavailableText() { return 'hidden'; }
function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
var lang = {};
function t(k) { return lang[k] || k; }
var toasts = [];
function toast(m, ty) { toasts.push([m, ty]); }
var tgPremiumPacks = [{id:'prem_3m', label:'Telegram Premium 3 міс'}, {id:'prem_6m', label:'Telegram Premium 6 міс'}];
var els = {};
function E(id) { if (!els[id]) els[id] = {value:'', style:{}}; return els[id]; }
var document = { getElementById: E };
var calls = [];
var curCat = null, curGroup = '';
function resetShop() { calls.push('reset'); E('gameIdInput').value=''; E('tgTagInput').value=''; E('starsAmountInput').value=''; }
async function selectPack(p) { calls.push('select:' + p); }
async function showTgShop(c) { calls.push('tg:' + c); E('tgTagInput').value=''; E('starsAmountInput').value=''; }
function selectTgPremPack(id) { calls.push('prem:' + id); }
function updateStarsPrice() { calls.push('starsPrice'); }
function activateMiniTab(tb) { calls.push('tab:' + tb); }
function openShopTabForRepeat() { activateMiniTab('shop'); }
var ordersHistoryCache = [];
''' + fns + r'''
var out = {};
var uc = {id:'A1', pack:'60 UC - 40 грн', player_id:'5123456789', player_nick:'Neo'};
var ucOld = {id:'A2', pack:'325 UC', player_id:'5123456789'};
var stars = {id:'B1', pack:'⭐ 150 Зірок Telegram', player_id:'durov'};
var prem = {id:'C1', pack:'Telegram Premium 6 міс', player_id:'@durov'};
var bonus = {id:'D1', pack:'⭐ 50 Stars (бонус)', player_id:'durov'};
var mix = {id:'E1', pack:'🎮 Мікс UC: 60 UC + 325 UC (385 UC)', player_id:'5123456789'};
var noId = {id:'F1', pack:'60 UC - 40 грн', player_id:''};
var badId = {id:'F2', pack:'60 UC - 40 грн', player_id:'abc'};
var prime = {id:'G1', pack:'👑 Prime 1 Місяць', player_id:'5123456789'};
out.kinds = [uc, ucOld, stars, prem, bonus, mix, noId, badId, prime].map(repeatHistoryKind);
out.ucOldKey = repeatHistoryUcPackKey('325 UC');
out.btn = repeatHistoryButtonHtml(uc);
serviceVisibility = {uc:false};
out.hiddenUcBtn = repeatHistoryButtonHtml(uc);
out.visibleStarsBtn = repeatHistoryButtonHtml(stars);
serviceVisibility = {tg_stars:false, tg_premium:false};
out.hiddenStarsBtn = repeatHistoryButtonHtml(stars);
out.hiddenPremBtn = repeatHistoryButtonHtml(prem);
serviceVisibility = {};
(async function(){
  ordersHistoryCache = [uc, stars, prem, bonus];
  await repeatHistoryOrder('A1');
  out.ucRun = {calls: calls.slice(), id: E('gameIdInput').value, nick: E('gameNickInput').value, toast: toasts.slice()};
  calls = []; toasts = [];
  await repeatHistoryOrder('B1');
  out.starsRun = {calls: calls.slice(), amt: E('starsAmountInput').value, tag: E('tgTagInput').value};
  calls = [];
  await repeatHistoryOrder('C1');
  out.premRun = {calls: calls.slice(), tag: E('tgTagInput').value};
  calls = []; toasts = [];
  serviceVisibility = {uc:false};
  await repeatHistoryOrder('A1');
  out.hiddenClick = {calls: calls.slice(), toasts: toasts.slice()};
  console.log(JSON.stringify(out));
})();
'''
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out["kinds"], ["uc", "uc", "stars", "premium", "", "", "", "", ""])
        self.assertEqual(out["ucOldKey"], "325 UC - 195 грн")
        self.assertIn("repeatHistoryOrder", out["btn"])
        self.assertIn('data-repeat-svc="uc"', out["btn"])
        self.assertEqual(out["hiddenUcBtn"], "")
        self.assertIn("repeat-order-btn", out["visibleStarsBtn"])
        self.assertEqual(out["hiddenStarsBtn"], "")
        self.assertEqual(out["hiddenPremBtn"], "")
        self.assertEqual(out["ucRun"]["id"], "5123456789")
        self.assertEqual(out["ucRun"]["nick"], "Neo")
        self.assertIn("tab:shop", out["ucRun"]["calls"])
        self.assertIn("select:60 UC - 40 грн", out["ucRun"]["calls"])
        self.assertEqual(out["ucRun"]["toast"][-1][0], "repeat_history_prefilled")
        self.assertEqual(out["starsRun"]["amt"], "150")
        self.assertEqual(out["starsRun"]["tag"], "@durov")
        self.assertIn("tg:stars", out["starsRun"]["calls"])
        self.assertIn("prem:prem_6m", out["premRun"]["calls"])
        self.assertEqual(out["premRun"]["tag"], "@durov")
        self.assertEqual(out["hiddenClick"]["calls"], [])
        self.assertEqual(out["hiddenClick"]["toasts"][-1][0], "hidden")


if __name__ == "__main__":
    unittest.main()
