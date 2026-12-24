"""Telegram Mini App initData validation and admin credential helpers."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from typing import Any


INIT_DATA_HEADER = "X-Telegram-Init-Data"
ADMIN_TOKEN_HEADER = "X-Admin-Token"
DEFAULT_INITDATA_MAX_AGE_SEC = 86400


def admin_password_configured(password: str | None) -> bool:
    return bool((password or "").strip())


def admin_password_matches(provided: str | None, configured: str | None) -> bool:
    """Constant-time password check. Never succeeds when ADMIN_PASSWORD is unset."""
    configured_pwd = (configured or "").strip()
    if not configured_pwd:
        return False
    provided_pwd = str(provided or "")
    if len(provided_pwd) != len(configured_pwd):
        # compare_digest still needs equal lengths; burn a dummy compare first.
        hmac.compare_digest(configured_pwd, configured_pwd)
        return False
    return hmac.compare_digest(provided_pwd, configured_pwd)


def _parse_init_data(init_data: str) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))


def build_telegram_init_data(fields: dict[str, Any], bot_token: str) -> str:
    """Create a signed initData query string. Used by tests."""
    payload = {str(k): str(v) for k, v in fields.items() if k != "hash"}
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(payload)


def validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_sec: int = DEFAULT_INITDATA_MAX_AGE_SEC,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate Telegram WebApp initData HMAC and return the signed user.

    Returns {"ok": True, "user_id": int, "user": dict, "parsed": dict}
    or {"ok": False, "error": str}.
    """
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw:
        return {"ok": False, "error": "missing initData"}
    if not token:
        return {"ok": False, "error": "bot token is not configured"}

    try:
        parsed = _parse_init_data(raw)
    except Exception:
        return {"ok": False, "error": "invalid initData"}

    received_hash = parsed.pop("hash", "")
    if not received_hash:
        return {"ok": False, "error": "missing signature"}

    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if len(computed) != len(received_hash) or not hmac.compare_digest(computed, received_hash):
        return {"ok": False, "error": "invalid signature"}

    auth_date_raw = parsed.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid auth_date"}
    now_ts = time.time() if now is None else float(now)
    if auth_date <= 0 or now_ts - auth_date > max_age_sec or auth_date - now_ts > 300:
        return {"ok": False, "error": "expired initData"}

    user_str = parsed.get("user", "")
    try:
        user_obj = json.loads(user_str) if user_str else {}
    except Exception:
        return {"ok": False, "error": "invalid user"}
    if not isinstance(user_obj, dict):
        return {"ok": False, "error": "invalid user"}
    try:
        user_id = int(user_obj.get("id", 0) or 0)
    except (TypeError, ValueError):
        user_id = 0
    if not user_id:
        return {"ok": False, "error": "no user"}

    return {"ok": True, "user_id": user_id, "user": user_obj, "parsed": parsed}


def claimed_user_id(params: dict | None = None, data: dict | None = None) -> int:
    raw = None
    if isinstance(data, dict) and "user_id" in data and data.get("user_id") not in (None, ""):
        raw = data.get("user_id")
    elif isinstance(params, dict) and "user_id" in params and params.get("user_id") not in (None, ""):
        raw = params.get("user_id")
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def user_id_matches_init_data(validated_user_id: int, claimed: int) -> bool:
    """Reject a client-supplied user_id that does not match signed initData."""
    if not claimed:
        return True
    return int(claimed) == int(validated_user_id)
