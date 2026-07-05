"""
signals.py — the three EOD accumulation signals, as pure DataFrame→Series fns.

Per CLAUDE.md, every signal takes a candle DataFrame for ONE symbol (sorted
ascending by date) and returns a pandas Series aligned to that frame's index.
No side effects, no I/O — easy to unit-test with synthetic data.

Signals (all "trailing" = the prior `window` days, EXCLUDING today, so there is
no look-ahead):
    volume_z       today's volume as a z-score vs the trailing window
    delivery_jump  today's delivery % as a z-score vs the trailing window
                   (rising delivery = people taking delivery = real accumulation)
    pv_divergence  elevated volume while price stays flat = stealth accumulation
                   (high volume + big price move is a visible breakout, not this)

These are screening heuristics, not proof of anything (see CLAUDE.md guardrails).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# Defaults — overridable per call; real thresholds get tuned in backtesting.
DEFAULT_WINDOW = 20
DEFAULT_FLAT_BAND = 0.05  # ±5% over the window still counts as "price flat"


def _trailing_zscore(
    series: pd.Series, window: int, min_periods: int | None
) -> pd.Series:
    """Z-score of each value vs the mean/std of the prior ``window`` values.

    Uses ``shift(1)`` so today's own value is excluded from its baseline
    (trailing, no look-ahead). Population std (ddof=0) for stability on short
    windows. Zero-variance baselines yield NaN rather than ±inf.
    """
    s = series.astype(float)
    mp = window if min_periods is None else min_periods
    trailing = s.shift(1).rolling(window=window, min_periods=mp)
    mean = trailing.mean()
    std = trailing.std(ddof=0)
    z = (s - mean) / std
    return z.replace([np.inf, -np.inf], np.nan)


def volume_z(
    df: pd.DataFrame, window: int = DEFAULT_WINDOW, min_periods: int | None = None
) -> pd.Series:
    """Today's volume vs the trailing-window mean/std, as a z-score.

    High positive = today's volume is unusually large vs recent history.
    Requires a 'volume' column.
    """
    return _trailing_zscore(df["volume"], window, min_periods).rename("volume_z")


def delivery_jump(
    df: pd.DataFrame, window: int = DEFAULT_WINDOW, min_periods: int | None = None
) -> pd.Series:
    """Today's delivery % vs the trailing-window mean/std, as a z-score.

    Rising delivery % means a larger share of volume is taken to demat rather
    than churned intraday — a hallmark of genuine accumulation. Requires a
    'delivery_pct' column (from bhavcopy; Kite candles do not have it).
    """
    return _trailing_zscore(df["delivery_pct"], window, min_periods).rename(
        "delivery_jump"
    )


def pv_divergence(
    df: pd.DataFrame,
    window: int = DEFAULT_WINDOW,
    flat_band: float = DEFAULT_FLAT_BAND,
    min_periods: int | None = None,
) -> pd.Series:
    """Elevated volume while price stays flat over the window = accumulation flag.

    Built from ``volume_z`` damped by how far price actually moved across the
    window:
        - only *elevated* volume counts (volume_z clipped at 0),
        - the damping factor falls linearly from 1 (price dead flat) to 0 once
          the absolute window return reaches ``flat_band``.
    So a quiet vol spike on a flat tape scores high; a vol spike that also ran
    the price (a visible breakout, up OR down) scores ~0. Requires 'close'.
    """
    vz = volume_z(df, window, min_periods).clip(lower=0)
    close = df["close"].astype(float)
    base = close.shift(window)
    window_return = (close - base) / base
    damp = (1.0 - window_return.abs() / flat_band).clip(lower=0.0)
    return (vz * damp).rename("pv_divergence")


def compute_all(
    df: pd.DataFrame,
    window: int = DEFAULT_WINDOW,
    flat_band: float = DEFAULT_FLAT_BAND,
    min_periods: int | None = None,
) -> pd.DataFrame:
    """Convenience: all three signals as columns, aligned to ``df``'s index.

    Pure — does not mutate ``df``. Missing optional columns (e.g. no
    'delivery_pct' on a Kite-only frame) yield an all-NaN column for that signal
    instead of raising, so the ranker can still blend what it has.
    """
    out = pd.DataFrame(index=df.index)
    out["volume_z"] = (
        volume_z(df, window, min_periods)
        if "volume" in df.columns
        else np.nan
    )
    out["delivery_jump"] = (
        delivery_jump(df, window, min_periods)
        if "delivery_pct" in df.columns
        else np.nan
    )
    out["pv_divergence"] = (
        pv_divergence(df, window, flat_band, min_periods)
        if {"volume", "close"} <= set(df.columns)
        else np.nan
    )
    return out
