"""Live Telegram Stars / Premium reference prices from Fragment.

Parses public HTML with a short timeout, caches the last good snapshot, and
never raises into checkout. If Fragment is unreachable the shop keeps using
the owner's configured UAH prices.
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import math
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone

STARS_URL = "https://fragment.com/stars/buy"
PREMIUM_URL = "https://fragment.com/premium/gift"
CACHE_TTL_SEC = 5 * 60
PERSIST_MAX_AGE_SEC = 24 * 60 * 60
HTTP_TIMEOUT_SEC = 4.5
USER_AGENT = "Mozilla/5.0 (compatible; NezukoUCShop/1.0; +fragment-prices)"

_lock = threading.Lock()
_cache = {"snapshot": None}
_fetch_impl = None
_persist_loader = None
_persist_saver = None

_TON_RATE_RE = re.compile(r'"tonRate"\s*:\s*([0-9]+(?:\.[0-9]+)?)')
_MINI_FRAC_RE = re.compile(r'<span class="mini-frac">([^<]*)</span>', re.I)
_STARS_ITEM_RE = re.compile(
    r'<input[^>]*name="stars"[^>]*value="(\d+)"[^>]*>'
    r'[\s\S]*?<div class="tm-value[^"]*icon-usd">([^<]+)</div>'
    r'[\s\S]*?<div class="tm-radio-desc[^"]*icon-ton">([^<]+)</div>',
    re.I,
)
_PREMIUM_ITEM_RE = re.compile(
    r'<input[^>]*name="months"[^>]*value="(\d+)"[^>]*>'
    r'[\s\S]*?<div class="tm-value[^"]*icon-ton">([^<]+)</div>'
    r'[\s\S]*?<div class="tm-radio-desc">([^<]+)</div>',
    re.I,
)


def set_fetch_impl(fn):
    global _fetch_impl
    _fetch_impl = fn


def set_persist_hooks(loader=None, saver=None):
    global _persist_loader, _persist_saver
    _persist_loader = loader
    _persist_saver = saver


def reset_cache():
    with _lock:
        _cache["snapshot"] = None


def _now_ts():
    return time.time()


def _iso(ts):
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return ""


def _http_get(url, timeout=HTTP_TIMEOUT_SEC):
    if _fetch_impl is not None:
        return _fetch_impl(url, timeout)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = "utf-8"
        try:
            charset = resp.headers.get_content_charset() or "utf-8"
        except Exception:
            pass
        return raw.decode(charset, errors="replace")


def _positive_float(value):
    try:
        text = html_lib.unescape(str(value or ""))
        text = text.replace("$", "").replace("&#036;", "").replace(",", "").replace(" ", "").strip()
        number = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _flatten_html(raw):
    text = str(raw or "")
    text = _MINI_FRAC_RE.sub(r"\1", text)
    return text


def parse_ton_rate(html):
    match = _TON_RATE_RE.search(html or "")
    if not match:
        return None
    return _positive_float(match.group(1))


def parse_stars_html(html):
    flat = _flatten_html(html)
    packages = {}
    for match in _STARS_ITEM_RE.finditer(flat):
        qty = int(match.group(1))
        usd = _positive_float(match.group(2))
        ton = _positive_float(match.group(3))
        if qty > 0 and usd and ton:
            packages[qty] = {"stars": qty, "usd": usd, "ton": ton}
    if not packages:
        return None
    sample_qty = 50 if 50 in packages else sorted(packages)[0]
    sample = packages[sample_qty]
    usd_per_star = sample["usd"] / float(sample_qty)
    ton_per_star = sample["ton"] / float(sample_qty)
    return {
        "packages": packages,
        "usd_per_star": usd_per_star,
        "ton_per_star": ton_per_star,
        "usd_per_100": usd_per_star * 100,
        "ton_per_100": ton_per_star * 100,
        "sample_stars": sample_qty,
        "sample_usd": sample["usd"],
        "sample_ton": sample["ton"],
    }


def parse_premium_html(html):
    flat = _flatten_html(html)
    packs = {}
    for match in _PREMIUM_ITEM_RE.finditer(flat):
        months = int(match.group(1))
        ton = _positive_float(match.group(2))
        usd = _positive_float(match.group(3))
        if months in (3, 6, 12) and usd and ton:
            packs[months] = {"months": months, "usd": usd, "ton": ton}
    if 3 not in packs or 6 not in packs or 12 not in packs:
        return None
    return packs


def _empty_snapshot(error=""):
    return {
        "ok": False,
        "fragment_available": False,
        "error": error or "Fragment тимчасово недоступний",
        "ton_usd": None,
        "stars": None,
        "premium": None,
        "updated_at": None,
        "updated_at_iso": "",
        "source": "",
    }


def _snapshot_from_parsed(stars, premium, ton_usd, source="fragment"):
    ts = _now_ts()
    return {
        "ok": True,
        "fragment_available": True,
        "error": "",
        "ton_usd": ton_usd,
        "stars": stars,
        "premium": {
            "3": premium[3],
            "6": premium[6],
            "12": premium[12],
        },
        "updated_at": ts,
        "updated_at_iso": _iso(ts),
        "source": source,
    }


def _load_persisted():
    if not _persist_loader:
        return None
    try:
        raw = _persist_loader()
        if not raw:
            return None
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, dict) and data.get("stars") and data.get("premium"):
            updated_at = float(data.get("updated_at") or 0)
            if updated_at <= 0 or (_now_ts() - updated_at) > PERSIST_MAX_AGE_SEC:
                logging.info("fragment persisted cache expired")
                return None
            data["fragment_available"] = True
            data["ok"] = True
            data["stale"] = True
            return data
    except Exception as exc:
        logging.info("fragment persisted cache load failed: %s", exc)
    return None


def _save_persisted(snapshot):
    if not _persist_saver or not snapshot:
        return
    try:
        payload = dict(snapshot)
        payload.pop("stale", None)
        _persist_saver(json.dumps(payload, ensure_ascii=False))
    except Exception as exc:
        logging.info("fragment persisted cache save failed: %s", exc)


def fetch_fragment_prices(force=False):
    with _lock:
        cached = dict(_cache["snapshot"]) if _cache.get("snapshot") else None
        if cached and not force:
            age = _now_ts() - float(cached.get("updated_at") or 0)
            if cached.get("fragment_available") and age <= CACHE_TTL_SEC:
                return cached
    try:
        stars_html = _http_get(STARS_URL)
        premium_html = _http_get(PREMIUM_URL)
        stars = parse_stars_html(stars_html)
        premium = parse_premium_html(premium_html)
        ton_usd = parse_ton_rate(stars_html) or parse_ton_rate(premium_html)
        if not stars or not premium:
            raise ValueError("Fragment HTML did not contain expected prices")
        snapshot = _snapshot_from_parsed(stars, premium, ton_usd)
        with _lock:
            _cache["snapshot"] = snapshot
        _save_persisted(snapshot)
        return dict(snapshot)
    except Exception as exc:
        logging.info("Fragment price fetch failed: %s", exc)
        if cached and cached.get("fragment_available"):
            stale = dict(cached)
            stale["stale"] = True
            stale["error"] = "Показано останній збережений курс Fragment"
            return stale
        persisted = _load_persisted()
        if persisted:
            with _lock:
                _cache["snapshot"] = persisted
            persisted = dict(persisted)
            persisted["error"] = "Показано останній збережений курс Fragment"
            return persisted
        return _empty_snapshot("Fragment тимчасово недоступний. Використовуються ваші ціни в гривнях.")


def public_fragment_payload(snapshot=None):
    snap = snapshot or fetch_fragment_prices()
    stars = snap.get("stars") or {}
    premium = snap.get("premium") or {}
    return {
        "ok": True,
        "fragment_available": bool(snap.get("fragment_available")),
        "error": snap.get("error") or "",
        "stale": bool(snap.get("stale")),
        "ton_usd": snap.get("ton_usd"),
        "updated_at": snap.get("updated_at"),
        "updated_at_iso": snap.get("updated_at_iso") or "",
        "stars": {
            "usd_per_star": stars.get("usd_per_star"),
            "ton_per_star": stars.get("ton_per_star"),
            "usd_per_100": stars.get("usd_per_100"),
            "ton_per_100": stars.get("ton_per_100"),
            "sample_stars": stars.get("sample_stars"),
            "sample_usd": stars.get("sample_usd"),
            "sample_ton": stars.get("sample_ton"),
        } if stars else None,
        "premium": {
            "3": premium.get("3"),
            "6": premium.get("6"),
            "12": premium.get("12"),
        } if premium else None,
    }


def fragment_usd_for_tg_order(kind, stars=0, premium_months=0, snapshot=None):
    snap = snapshot or fetch_fragment_prices()
    if not snap.get("fragment_available"):
        return None
    if kind == "stars":
        per = ((snap.get("stars") or {}).get("usd_per_star"))
        if not per or int(stars or 0) <= 0:
            return None
        return float(per) * int(stars)
    if kind == "premium":
        pack = (snap.get("premium") or {}).get(str(int(premium_months or 0)))
        if not pack:
            return None
        return float(pack.get("usd") or 0) or None
    return None
