"""
liquidity_ctx.py — liquidity context for the bid-stacking detector (Phase 1).

Two inputs the snapshot detector needs about a symbol:
  - adv_turnover(symbol): ~20-trading-day average daily turnover (Rs), from the
    candle store. Slow-moving "is the name thin?" input — cached per session,
    recomputed when the date rolls (nightly). Turnover is approximated as
    mean(close * volume) since the candle store doesn't keep a turnover column.
  - recent_executed_qty(symbol): qty actually TRADED in the last window_s
    seconds, from the live tick stream (delta of cumulative volume_traded across
    a small per-symbol rolling buffer). "Is it actually transacting?" input.

LiquidityContext bundles both plus the is_thin verdict, ready to hand to
bid_stacking.assess_bid_stacking. Thresholds are UNTUNED placeholders.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import date

import pandas as pd

import db

# --- UNTUNED placeholders ---
THIN_TURNOVER_RS = 50_00_000   # <= Rs 50 lakh avg daily turnover => "thin"
ADV_WINDOW_DAYS = 20           # trailing window for average daily turnover
EXEC_WINDOW_S = 60.0           # rolling window for recently-executed quantity


@dataclass
class LiquidityContext:
    symbol: str
    adv_turnover: float          # avg daily turnover (Rs), ~ADV_WINDOW_DAYS
    recent_executed_qty: float   # qty traded in the last window_s
    is_thin: bool
    window_s: float


class LiquidityProvider:
    """Computes liquidity context: ADV from the candle store, executed-qty from
    a live rolling buffer fed by the tick path."""

    def __init__(
        self,
        *,
        thin_turnover: float = THIN_TURNOVER_RS,
        adv_window: int = ADV_WINDOW_DAYS,
        window_s: float = EXEC_WINDOW_S,
    ) -> None:
        self.thin_turnover = thin_turnover
        self.adv_window = adv_window
        self.window_s = window_s
        self._adv_cache: dict[str, tuple[float, str]] = {}     # symbol -> (turnover, date)
        self._buffers: dict[str, deque] = {}                   # symbol -> (ts, cum_vol)

    # ---- ADV turnover (slow, from candles; cached per day) ----
    def adv_turnover(self, symbol: str, conn=None) -> float:
        today = date.today().isoformat()
        cached = self._adv_cache.get(symbol)
        if cached and cached[1] == today:
            return cached[0]
        cdf = db.get_candles(symbol, conn)
        if cdf.empty:
            value = 0.0
        else:
            tail = cdf.tail(self.adv_window)
            turn = (tail["close"] * tail["volume"]).mean()
            value = float(turn) if pd.notna(turn) else 0.0
        self._adv_cache[symbol] = (value, today)
        return value

    def refresh_adv(self) -> None:
        """Drop the ADV cache so the next call recomputes (call nightly)."""
        self._adv_cache.clear()

    # ---- recently-executed qty (fast, from the live tick stream) ----
    def observe(self, symbol: str, ts: float, volume_traded: float) -> None:
        """Record a tick's cumulative ``volume_traded`` into the rolling buffer."""
        if volume_traded is None:
            return
        buf = self._buffers.get(symbol)
        if buf is None:
            buf = deque()
            self._buffers[symbol] = buf
        buf.append((float(ts), float(volume_traded)))
        cutoff = float(ts) - self.window_s
        while buf and buf[0][0] < cutoff:
            buf.popleft()

    def recent_executed_qty(self, symbol: str) -> float:
        """Qty traded in the window = newest cumulative volume - oldest in window.

        Resets gracefully across the daily volume rollover (delta clamped >= 0).
        """
        buf = self._buffers.get(symbol)
        if not buf or len(buf) < 2:
            return 0.0
        return max(0.0, buf[-1][1] - buf[0][1])

    # ---- bundle ----
    def context(self, symbol: str, conn=None) -> LiquidityContext:
        adv = self.adv_turnover(symbol, conn)
        return LiquidityContext(
            symbol=symbol,
            adv_turnover=adv,
            recent_executed_qty=self.recent_executed_qty(symbol),
            is_thin=adv <= self.thin_turnover,
            window_s=self.window_s,
        )
