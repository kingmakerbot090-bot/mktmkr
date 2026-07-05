"""
historical.py — Kite Connect historical OHLCV candles, hard-throttled to 3 req/s.

The Kite Historical API gives OHLCV candles only — NO delivery % and NO
order-book depth (those come from bhavcopy and the live WebSocket respectively).
Its documented rate limit is **3 requests/second**, and exceeding it gets the
app throttled, so every call here goes through a mandatory rate limiter.

Public API:
    RateLimiter(rate=3, per=1.0)          # sliding-window limiter (thread-safe)
    fetch_candles(kite, token, frm, to, interval) -> pd.DataFrame
    fetch_many(kite, tokens, frm, to, interval) -> dict[int, pd.DataFrame]

Notes:
  - Kite caps a single historical_data call by interval (e.g. ~2000 daily
    candles / ~60 days of minute data). Long ranges should be chunked by the
    caller; this module focuses on the throttle + tidy DataFrame contract.
  - The limiter is process-wide by default so independent callers still share
    the 3 req/s budget against the same Kite app key.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import date, datetime

import pandas as pd

# Kite historical candle dicts -> we keep these, in this order.
_CANDLE_COLS = ["date", "open", "high", "low", "close", "volume"]


class RateLimiter:
    """Sliding-window rate limiter: at most ``rate`` calls per ``per`` seconds.

    Thread-safe. ``acquire()`` blocks until a call is allowed, then records it.
    A sliding window (vs a fixed min-interval) lets short bursts proceed while
    still guaranteeing the cap over any trailing ``per``-second window — exactly
    what the Kite 3 req/s limit needs.
    """

    def __init__(self, rate: int = 3, per: float = 1.0) -> None:
        if rate < 1:
            raise ValueError("rate must be >= 1")
        self.rate = rate
        self.per = per
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until a slot is free in the trailing window, then claim it."""
        while True:
            with self._lock:
                now = time.monotonic()
                # drop timestamps that have aged out of the window
                while self._calls and now - self._calls[0] >= self.per:
                    self._calls.popleft()
                if len(self._calls) < self.rate:
                    self._calls.append(now)
                    return
                # must wait until the oldest call exits the window
                sleep_for = self.per - (now - self._calls[0])
            # sleep outside the lock so other threads can re-check
            time.sleep(max(sleep_for, 0.0))

    def __enter__(self) -> "RateLimiter":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        return None


# Process-wide limiter shared by all callers using this module's helpers.
_LIMITER = RateLimiter(rate=3, per=1.0)


def _to_dataframe(candles: list[dict]) -> pd.DataFrame:
    """Normalize Kite's list-of-dicts candle payload into a tidy DataFrame."""
    if not candles:
        return pd.DataFrame(columns=_CANDLE_COLS)
    df = pd.DataFrame(candles)
    # Kite returns tz-aware datetimes; normalize to naive dates for storage.
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    for col in ["open", "high", "low", "close", "volume"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df[[c for c in _CANDLE_COLS if c in df.columns]].reset_index(drop=True)


def fetch_candles(
    kite,
    instrument_token: int,
    frm: date | datetime | str,
    to: date | datetime | str,
    interval: str = "day",
    *,
    continuous: bool = False,
    oi: bool = False,
    limiter: RateLimiter | None = None,
) -> pd.DataFrame:
    """Fetch OHLCV candles for one instrument, rate-limited to 3 req/s.

    Args:
        kite: authenticated KiteConnect client (see auth.get_kite).
        instrument_token: Kite numeric instrument token.
        frm, to: inclusive date range (date/datetime or 'YYYY-MM-DD' string).
        interval: 'minute', 'day', '5minute', '60minute', etc.
        continuous: continuous data for futures (rarely needed here).
        oi: include open-interest column (F&O only).
        limiter: override the shared limiter (mainly for tests).

    Returns:
        DataFrame with columns: date, open, high, low, close, volume.
    """
    lim = limiter or _LIMITER
    lim.acquire()
    candles = kite.historical_data(
        instrument_token, frm, to, interval, continuous=continuous, oi=oi
    )
    return _to_dataframe(candles)


def fetch_many(
    kite,
    instrument_tokens: list[int],
    frm: date | datetime | str,
    to: date | datetime | str,
    interval: str = "day",
    *,
    limiter: RateLimiter | None = None,
) -> dict[int, pd.DataFrame]:
    """Fetch candles for many instruments sequentially under the 3 req/s cap.

    Returns a mapping of instrument_token -> DataFrame. Per-token failures are
    surfaced as an empty DataFrame for that token rather than aborting the loop,
    so one bad token doesn't sink a whole universe pull.
    """
    lim = limiter or _LIMITER
    out: dict[int, pd.DataFrame] = {}
    for token in instrument_tokens:
        try:
            out[token] = fetch_candles(
                kite, token, frm, to, interval, limiter=lim
            )
        except Exception as exc:  # noqa: BLE001 — keep the batch alive
            print(f"[historical] token {token} failed: {exc}")
            out[token] = pd.DataFrame(columns=_CANDLE_COLS)
    return out
