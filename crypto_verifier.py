"""Automatic on-chain verification of incoming GRAM (native TON) and USDT (TON jetton) payments.

Read-only public blockchain lookups. No wallet seed or private key is ever used.

Sources: TonCenter API v3 first, TonAPI v2 as fallback.
Every candidate transfer is normalised into a dict:
    {"tx_hash", "utime", "destination", "amount_units", "comment",
     "currency", "bounced", "aborted", "incoming", "jetton_master", "source"}
and then checked against the order with strict rules (see match_transfer).
"""
from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import threading
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING

USDT_TON_JETTON_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
TONCENTER_BASE = "https://toncenter.com"
TONCENTER_HEADERS = {"User-Agent": "nezuko-shop/1.0"}
TONAPI_BASE = "https://tonapi.io/v2"
HTTP_TIMEOUT_SEC = 12
FETCH_LIMIT = 100
TIME_SKEW_SEC = 60
SUPPORTED_CURRENCIES = ("GRAM", "USDT_TON")

_http_impl = None
# Anonymous TonCenter allows about 1 request per second.
_TONCENTER_MIN_INTERVAL_SEC = 1.1
_toncenter_gate = threading.Lock()
_toncenter_last = 0.0


def set_http_impl(fn):
    """Inject HTTP getter for tests: fn(url, headers, timeout) -> (status, parsed_json)."""
    global _http_impl
    _http_impl = fn


def _default_http(url, headers=None, timeout=HTTP_TIMEOUT_SEC):
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        status = exc.code
    try:
        data = json.loads(raw.decode("utf-8")) if raw else None
    except Exception:
        data = None
    return status, data


def _http(url, headers=None, timeout=HTTP_TIMEOUT_SEC):
    impl = _http_impl or _default_http
    return impl(url, headers, timeout)


def _toncenter_pace():
    """Space TonCenter calls by >= 1.1 s. No sleep while a test transport is injected."""
    global _toncenter_last
    with _toncenter_gate:
        interval = float(_TONCENTER_MIN_INTERVAL_SEC or 0)
        if _toncenter_last and interval > 0 and _http_impl is None:
            wait = interval - (time.monotonic() - _toncenter_last)
            if wait > 0:
                time.sleep(wait)
        _toncenter_last = time.monotonic()


# ── address / hash normalisation ──────────────────────────────────────────

def _b64_addr_key(addr):
    """Normalize a TON address (raw 0:<hex> or friendly EQ/UQ...) to its 32-byte hash hex."""
    if isinstance(addr, dict):
        addr = addr.get("address")
    raw = str(addr or "").strip()
    if not raw:
        return ""
    if ":" in raw:
        wc, _, h = raw.partition(":")
        h = h.strip().lower()
        if len(h) != 64:
            return ""
        try:
            int(h, 16)
        except ValueError:
            return ""
        return f"{wc.strip()}:{h}"
    try:
        decoded = base64.b64decode(raw.replace("-", "+").replace("_", "/") + "=" * (-len(raw) % 4))
    except Exception:
        return ""
    if len(decoded) != 36:
        return ""
    payload, checksum = decoded[:34], decoded[34:]
    if _crc16(payload) != ((checksum[0] << 8) | checksum[1]):
        return ""
    wc = payload[1] if payload[1] < 128 else payload[1] - 256
    return f"{wc}:{payload[2:34].hex()}"


def _crc16(data):
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def normalize_tx_hash(value):
    """Canonical lowercase hex hash (TonCenter returns base64, TonAPI hex)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) == 64:
        try:
            int(raw, 16)
            return raw.lower()
        except ValueError:
            pass
    try:
        decoded = base64.b64decode(raw.replace("-", "+").replace("_", "/") + "=" * (-len(raw) % 4))
        if len(decoded) == 32:
            return decoded.hex()
    except Exception:
        pass
    return raw.lower()


# ── BOC text comment decoding (fallback when API gives no decoded comment) ──

def _read_cell_bits(boc):
    """Minimal BoC reader: returns list of (data_bytes, bit_len, refs) for ordinary cells."""
    if len(boc) < 6 or boc[:4] != b"\xb5\xee\x9c\x72":
        raise ValueError("not a boc")
    flags = boc[4]
    has_idx = bool(flags & 0x80)
    has_crc = bool(flags & 0x40)
    size = flags & 0x07
    pos = 5
    off_bytes = boc[pos]
    pos += 1

    def read_n(n):
        nonlocal pos
        v = int.from_bytes(boc[pos:pos + n], "big")
        pos += n
        return v

    cells_n = read_n(size)
    roots_n = read_n(size)
    read_n(size)  # absent
    read_n(off_bytes)  # tot size
    roots = [read_n(size) for _ in range(roots_n)]
    if has_idx:
        pos += cells_n * off_bytes
    cells = []
    for _ in range(cells_n):
        d1 = boc[pos]
        d2 = boc[pos + 1]
        pos += 2
        if d1 & 0x08:
            raise ValueError("exotic cell")
        refs_n = d1 & 0x07
        data_len = (d2 >> 1) + (d2 & 1)
        data = boc[pos:pos + data_len]
        pos += data_len
        bit_len = data_len * 8
        if d2 & 1 and data:
            last = data[-1]
            # completion tag: lowest set bit
            pad = 0
            while pad < 8 and not (last & (1 << pad)):
                pad += 1
            bit_len -= pad + 1
        refs = [read_n(size) for _ in range(refs_n)]
        cells.append((data, bit_len, refs))
    if has_crc:
        pass
    return cells, roots


def decode_text_comment_boc(body_b64):
    """Decode a base64 BoC message body into its text comment, or ''."""
    raw = str(body_b64 or "").strip()
    if not raw:
        return ""
    try:
        boc = base64.b64decode(raw.replace("-", "+").replace("_", "/") + "=" * (-len(raw) % 4))
        cells, roots = _read_cell_bits(boc)
        if not roots:
            return ""
        idx = roots[0]
        chunks = []
        seen = set()
        first = True
        while idx is not None and idx not in seen and 0 <= idx < len(cells):
            seen.add(idx)
            data, bit_len, refs = cells[idx]
            if bit_len % 8:
                return ""
            data = data[: bit_len // 8]
            if first:
                if len(data) < 4 or data[:4] != b"\x00\x00\x00\x00":
                    return ""
                data = data[4:]
                first = False
            chunks.append(data)
            idx = refs[0] if refs else None
        return b"".join(chunks).decode("utf-8", errors="strict")
    except Exception:
        return ""


def _comment_from_decoded(decoded):
    if not isinstance(decoded, dict):
        return ""
    kind = str(decoded.get("type") or decoded.get("@type") or "")
    if kind != "text_comment":
        return ""
    return str(decoded.get("comment") or decoded.get("text") or "")


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _truthy(value):
    return value is True or str(value).strip().lower() == "true"


# ── TonCenter v3 parsers ──────────────────────────────────────────────────

def parse_toncenter_native(payload, wallet):
    out = []
    wallet_key = _b64_addr_key(wallet)
    for tx in (payload or {}).get("transactions") or []:
        if not isinstance(tx, dict):
            continue
        im = tx.get("in_msg") if isinstance(tx.get("in_msg"), dict) else {}
        desc = tx.get("description") if isinstance(tx.get("description"), dict) else {}
        content = im.get("message_content") if isinstance(im.get("message_content"), dict) else {}
        comment = _comment_from_decoded(content.get("decoded"))
        if not comment and content.get("body"):
            comment = decode_text_comment_boc(content.get("body"))
        source = im.get("source")
        incoming = bool(source) and str(im.get("msg_type") or "int_msg") != "ext_in_msg"
        aborted = _truthy(desc.get("aborted"))
        compute = desc.get("compute_ph") if isinstance(desc.get("compute_ph"), dict) else {}
        if compute and compute.get("success") is False:
            aborted = True
        if compute and compute.get("skipped") is True:
            aborted = True
        action = desc.get("action") if isinstance(desc.get("action"), dict) else {}
        if action and action.get("success") is False:
            aborted = True
        bounced = _truthy(im.get("bounced"))
        for om in tx.get("out_msgs") or []:
            if isinstance(om, dict) and _truthy(om.get("bounced")):
                bounced = True
        account_key = _b64_addr_key(tx.get("account"))
        dest = im.get("destination")
        if account_key and wallet_key and account_key != wallet_key:
            dest = ""  # not our account's transaction
        out.append({
            "tx_hash": normalize_tx_hash(tx.get("hash")),
            "utime": _int(tx.get("now")),
            "destination": dest or "",
            "amount_units": _int(im.get("value")) or 0,
            "comment": comment,
            "currency": "GRAM",
            "bounced": bounced,
            "aborted": aborted,
            "incoming": incoming,
            "jetton_master": "",
            "source": "toncenter",
        })
    return out


def parse_toncenter_jettons(payload):
    out = []
    for jt in (payload or {}).get("jetton_transfers") or []:
        if not isinstance(jt, dict):
            continue
        comment = _comment_from_decoded(jt.get("decoded_forward_payload"))
        if not comment and jt.get("forward_payload"):
            comment = decode_text_comment_boc(jt.get("forward_payload"))
        out.append({
            "tx_hash": normalize_tx_hash(jt.get("transaction_hash")),
            "utime": _int(jt.get("transaction_now")),
            "destination": jt.get("destination") or "",
            "amount_units": _int(jt.get("amount")) or 0,
            "comment": comment,
            "currency": "USDT_TON",
            "bounced": False,
            "aborted": _truthy(jt.get("transaction_aborted")),
            "incoming": True,
            "jetton_master": jt.get("jetton_master") or "",
            "source": "toncenter",
        })
    return out


# ── TonAPI v2 parsers ─────────────────────────────────────────────────────

def parse_tonapi_native(payload, wallet):
    out = []
    wallet_key = _b64_addr_key(wallet)
    for tx in (payload or {}).get("transactions") or []:
        if not isinstance(tx, dict):
            continue
        im = tx.get("in_msg") if isinstance(tx.get("in_msg"), dict) else {}
        body = im.get("decoded_body") if isinstance(im.get("decoded_body"), dict) else {}
        comment = ""
        if str(im.get("decoded_op_name") or "") == "text_comment":
            comment = str(body.get("text") or "")
        if not comment and im.get("raw_body"):
            comment = decode_text_comment_boc(im.get("raw_body"))
        incoming = str(im.get("msg_type") or "") == "int_msg" and bool(im.get("source"))
        aborted = _truthy(tx.get("aborted")) or tx.get("success") is False
        bounced = _truthy(im.get("bounced"))
        for om in tx.get("out_msgs") or []:
            if isinstance(om, dict) and _truthy(om.get("bounced")):
                bounced = True
        account_key = _b64_addr_key(tx.get("account"))
        dest = im.get("destination") or ""
        if account_key and wallet_key and account_key != wallet_key:
            dest = ""
        out.append({
            "tx_hash": normalize_tx_hash(tx.get("hash")),
            "utime": _int(tx.get("utime")),
            "destination": dest,
            "amount_units": _int(im.get("value")) or 0,
            "comment": comment,
            "currency": "GRAM",
            "bounced": bounced,
            "aborted": aborted,
            "incoming": incoming,
            "jetton_master": "",
            "source": "tonapi",
        })
    return out


def parse_tonapi_events(payload, wallet):
    """Jetton transfers received by wallet, from TonAPI account events."""
    out = []
    wallet_key = _b64_addr_key(wallet)
    for ev in (payload or {}).get("events") or []:
        if not isinstance(ev, dict):
            continue
        in_progress = _truthy(ev.get("in_progress"))
        for act in ev.get("actions") or []:
            if not isinstance(act, dict) or act.get("type") != "JettonTransfer":
                continue
            jt = act.get("JettonTransfer") if isinstance(act.get("JettonTransfer"), dict) else {}
            jetton = jt.get("jetton") if isinstance(jt.get("jetton"), dict) else {}
            base_txs = [normalize_tx_hash(h) for h in (act.get("base_transactions") or []) if h]
            # Stable id: prefer the event id (trace root hash) — unique per transfer trace.
            tx_hash = normalize_tx_hash(ev.get("event_id")) or (base_txs[-1] if base_txs else "")
            recipient = jt.get("recipient")
            out.append({
                "tx_hash": tx_hash,
                "alt_hashes": base_txs,
                "utime": _int(ev.get("timestamp")),
                "destination": recipient or "",
                "amount_units": _int(jt.get("amount")) or 0,
                "comment": str(jt.get("comment") or ""),
                "currency": "USDT_TON",
                "bounced": False,
                "aborted": in_progress or str(act.get("status") or "ok") != "ok",
                "incoming": _b64_addr_key(recipient) == wallet_key if wallet_key else False,
                "jetton_master": jetton.get("address") or "",
                "source": "tonapi",
            })
    return out


# ── fetching ──────────────────────────────────────────────────────────────

class FetchError(Exception):
    pass


def _toncenter_fetch(wallet, currency):
    quoted = urllib.parse.quote(wallet, safe="")
    if currency == "GRAM":
        url = f"{TONCENTER_BASE}/api/v3/transactions?account={quoted}&limit={FETCH_LIMIT}&sort=desc"
        _toncenter_pace()
        st, data = _http(url, TONCENTER_HEADERS, HTTP_TIMEOUT_SEC)
        if st != 200 or not isinstance(data, dict) or not isinstance(data.get("transactions"), list):
            raise FetchError(f"toncenter HTTP {st}")
        return parse_toncenter_native(data, wallet)
    master = urllib.parse.quote(USDT_TON_JETTON_MASTER, safe="")
    # NOTE: TonCenter v3 ignores a "destination=" filter (returns unrelated transfers),
    # while "owner_address=" returns transfers where the account is sender or recipient.
    url = (
        f"{TONCENTER_BASE}/api/v3/jetton/transfers?owner_address={quoted}"
        f"&jetton_master={master}&limit={FETCH_LIMIT}&sort=desc"
    )
    _toncenter_pace()
    st, data = _http(url, TONCENTER_HEADERS, HTTP_TIMEOUT_SEC)
    if st != 200 or not isinstance(data, dict) or not isinstance(data.get("jetton_transfers"), list):
        raise FetchError(f"toncenter HTTP {st}")
    return parse_toncenter_jettons(data)


def _tonapi_fetch(wallet, currency):
    quoted = urllib.parse.quote(wallet, safe="")
    if currency == "GRAM":
        url = f"{TONAPI_BASE}/blockchain/accounts/{quoted}/transactions?limit={FETCH_LIMIT}"
        st, data = _http(url, {"User-Agent": "nezuko-shop/1.0"}, HTTP_TIMEOUT_SEC)
        if st != 200 or not isinstance(data, dict) or not isinstance(data.get("transactions"), list):
            raise FetchError(f"tonapi HTTP {st}")
        return parse_tonapi_native(data, wallet)
    url = f"{TONAPI_BASE}/accounts/{quoted}/events?limit={FETCH_LIMIT}"
    st, data = _http(url, {"User-Agent": "nezuko-shop/1.0"}, HTTP_TIMEOUT_SEC)
    if st != 200 or not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise FetchError(f"tonapi HTTP {st}")
    return parse_tonapi_events(data, wallet)


def fetch_incoming(wallet, currency):
    """Return (transfers, source_name). TonCenter first, TonAPI fallback. Raises FetchError."""
    wallet = str(wallet or "").strip()
    currency = str(currency or "").strip().upper()
    if not wallet or currency not in SUPPORTED_CURRENCIES:
        raise FetchError("bad wallet or currency")
    reasons = []
    try:
        return _toncenter_fetch(wallet, currency), "toncenter"
    except Exception as exc:
        reasons.append(f"toncenter: {exc}")
    try:
        return _tonapi_fetch(wallet, currency), "tonapi"
    except Exception as exc:
        reasons.append(f"tonapi: {exc}")
    raise FetchError("; ".join(reasons))


# ── matching ──────────────────────────────────────────────────────────────

def order_created_ts(created_at):
    """orders.created_at is written with datetime.now() (server local time)."""
    if isinstance(created_at, (int, float)):
        return float(created_at)
    raw = str(created_at or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw[:26], fmt).timestamp()
        except ValueError:
            continue
    return None


def expected_units(order):
    """Expected amount in nanotons (GRAM) or micro-USDT, rounded up. None if invalid."""
    currency = str(order.get("crypto_currency") or "").strip().upper()
    try:
        amount = Decimal(str(order.get("crypto_amount") or "").strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    scale = Decimal(10) ** (9 if currency == "GRAM" else 6)
    return int((amount * scale).to_integral_value(rounding=ROUND_CEILING))


def order_eligible(order):
    """Return (ok, reason)."""
    currency = str(order.get("crypto_currency") or "").strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        return False, "currency"
    if not _b64_addr_key(order.get("crypto_wallet_address")):
        return False, "wallet"
    if not str(order.get("crypto_memo") or "").strip():
        return False, "memo"
    if expected_units(order) is None:
        return False, "crypto_amount"
    try:
        uah = Decimal(str(order.get("amount") if order.get("amount") is not None else "0").strip() or "0")
    except (InvalidOperation, ValueError):
        return False, "amount"
    if not uah.is_finite() or uah <= 0:
        return False, "amount"
    if order_created_ts(order.get("created_at")) is None:
        return False, "created_at"
    return True, ""


def transfer_matches(order, tr):
    ok, _ = order_eligible(order)
    if not ok or not isinstance(tr, dict):
        return False
    currency = str(order.get("crypto_currency") or "").strip().upper()
    if tr.get("currency") != currency:
        return False
    if not tr.get("incoming") or tr.get("bounced") or tr.get("aborted"):
        return False
    wallet_key = _b64_addr_key(order.get("crypto_wallet_address"))
    if not wallet_key or _b64_addr_key(tr.get("destination")) != wallet_key:
        return False
    if currency == "USDT_TON":
        if _b64_addr_key(tr.get("jetton_master")) != _b64_addr_key(USDT_TON_JETTON_MASTER):
            return False
    expected = expected_units(order)
    actual = tr.get("amount_units")
    if not isinstance(actual, int) or actual < expected:
        return False
    memo = str(order.get("crypto_memo") or "").strip().upper()
    comment = str(tr.get("comment") or "").strip().upper()
    if not memo or comment != memo:
        return False
    created = order_created_ts(order.get("created_at"))
    utime = tr.get("utime")
    if created is None or not isinstance(utime, int) or utime < created - TIME_SKEW_SEC:
        return False
    if not tr.get("tx_hash"):
        return False
    return True


def find_matching_transfer(order, transfers):
    for tr in transfers or []:
        if transfer_matches(order, tr):
            return tr
    return None
