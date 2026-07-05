"""
auth.py — Zerodha Kite Connect authentication with daily token caching.

Kite access tokens expire every day at ~6 AM IST. This module:
  - caches the access token to disk tagged with the trading date it's valid for
  - reuses a still-valid cached token automatically
  - prompts a clean re-login (request_token -> access_token) when expired
  - never stores api_secret anywhere on disk

Usage:
    from auth import get_kite
    kite = get_kite()          # returns an authenticated KiteConnect client

Env (.env):
    KITE_API_KEY=xxxx
    KITE_API_SECRET=xxxx
"""

from __future__ import annotations

import json
import os
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from kiteconnect import KiteConnect

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")
TOKEN_CACHE = Path(__file__).parent / ".kite_token.json"
# Kite tokens invalidate around 6 AM IST. We treat the "session date" as the
# date of the most recent 6 AM boundary, so a token cached yesterday afternoon
# is correctly seen as stale this morning.
TOKEN_RESET = time(6, 0)


def _session_date(now: datetime | None = None) -> str:
    """Return the trading-session date string a token is valid for.

    Any moment before 06:00 IST belongs to the previous calendar day's session
    (the token from yesterday is still valid until the 6 AM reset).
    """
    now = now or datetime.now(IST)
    boundary = now.replace(
        hour=TOKEN_RESET.hour, minute=TOKEN_RESET.minute, second=0, microsecond=0
    )
    effective = now if now >= boundary else now - timedelta(days=1)
    return effective.strftime("%Y-%m-%d")


def _load_cached_token() -> str | None:
    """Return a cached access_token if it is valid for the current session."""
    if not TOKEN_CACHE.exists():
        return None
    try:
        data = json.loads(TOKEN_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    if data.get("session_date") != _session_date():
        return None
    return data.get("access_token")


def _save_token(access_token: str) -> None:
    payload = {"session_date": _session_date(), "access_token": access_token}
    TOKEN_CACHE.write_text(json.dumps(payload))
    # access token is a secret — keep it owner-readable only
    try:
        os.chmod(TOKEN_CACHE, 0o600)
    except OSError:
        pass  # best effort (e.g. Windows)


def _interactive_login(kite: KiteConnect, api_secret: str) -> str:
    """Walk the user through the request_token -> access_token exchange."""
    login_url = kite.login_url()
    print("\n=== Kite re-login required (token expired or missing) ===")
    print("1. Open this URL in a browser and log in:")
    print(f"   {login_url}")
    print("2. After login you are redirected to your redirect URL.")
    print("   Copy the `request_token` value from that URL.\n")
    request_token = input("Paste request_token here: ").strip()

    session = kite.generate_session(request_token, api_secret=api_secret)
    access_token = session["access_token"]
    _save_token(access_token)
    print("Login OK — token cached for today's session.\n")
    return access_token


def get_kite(force_relogin: bool = False) -> KiteConnect:
    """Return an authenticated KiteConnect client.

    Reuses today's cached token if present; otherwise runs interactive login.
    Set force_relogin=True to ignore the cache.
    """
    api_key = os.environ.get("KITE_API_KEY")
    api_secret = os.environ.get("KITE_API_SECRET")
    if not api_key or not api_secret:
        raise RuntimeError(
            "KITE_API_KEY / KITE_API_SECRET not set. Copy .env.example to .env "
            "and fill them in."
        )

    kite = KiteConnect(api_key=api_key)

    token = None if force_relogin else _load_cached_token()
    if token:
        kite.set_access_token(token)
        # Verify the token is actually live; if revoked, fall through to login.
        try:
            kite.profile()
            return kite
        except Exception:  # TokenException etc. — token dead, re-login
            pass

    token = _interactive_login(kite, api_secret)
    kite.set_access_token(token)
    return kite


if __name__ == "__main__":
    k = get_kite()
    print("Authenticated as:", k.profile().get("user_name"))
