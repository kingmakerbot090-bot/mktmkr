"""
n500_scanner.py — Nifty 500 volume-spike + liquidity + momentum scanner.

Three conditions, ALL must pass:
  1. VOLUME SPIKE : yesterday's volume > multiplier * mean(last 5 sessions'
                    volume, INCLUDING yesterday itself). Multiplier default 1.0.
  2. VALUE FLOOR  : yesterday's traded VALUE >= Rs 20 crore (uses bhavcopy
                    turnover directly; no price*qty approximation needed).
  3. MOMENTUM     : right now, LTP > yesterday's close (checked live via
                    kite.quote whenever the scan runs).

This is a MOMENTUM/INTEREST scanner (liquid names, real money, continuing
move) — a sibling of the manipulation screener, not part of it. It shares the
data layer (bhavcopy store, auth) but keeps its own module and output.

Note on the baseline choice (user-specified): the 5-session average INCLUDES
the spike day. Mathematically this means with multiplier=1.0 a stock passes
when yesterday's volume exceeds the average it itself is part of — i.e.
yesterday was above the recent norm. It is a LOOSE gate by design; tighten via
`multiplier` when wanted.

Pure functions below; IO (bhavcopy pull, quote calls) lives in the runner.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

RS_20_CRORE = 20_00_00_000  # Rs 20,00,00,000


@dataclass
class EodRow:
    """Per-symbol EOD facts for the spike/value filters (from bhavcopy store)."""
    symbol: str
    volumes_5d: list[float]   # last 5 sessions' volume, OLDEST FIRST,
                              # element [-1] IS yesterday (spike day included)
    turnover_yday: float      # yesterday's traded value in Rs
    close_yday: float         # yesterday's close (prev close for momentum)


@dataclass
class ScanHit:
    symbol: str
    vol_yday: float
    vol_avg5: float
    spike_ratio: float        # vol_yday / vol_avg5
    turnover_yday: float
    close_yday: float
    ltp: float | None         # filled at the live stage
    momentum: bool | None     # LTP > close_yday (None until live stage)

    def to_dict(self) -> dict:
        return asdict(self)


def eod_pass(
    row: EodRow,
    *,
    multiplier: float = 1.0,
    min_turnover: float = RS_20_CRORE,
    window: int = 5,
) -> ScanHit | None:
    """Apply filters 1 (volume spike) and 2 (value floor). None if fails."""
    vols = row.volumes_5d
    if len(vols) < window:            # not enough history (new listing etc.)
        return None
    vols = vols[-window:]
    avg5 = sum(vols) / window
    vol_yday = vols[-1]
    if avg5 <= 0:
        return None
    if vol_yday <= multiplier * avg5:  # strict: must EXCEED
        return None
    if row.turnover_yday < min_turnover:
        return None
    return ScanHit(
        symbol=row.symbol,
        vol_yday=vol_yday,
        vol_avg5=avg5,
        spike_ratio=vol_yday / avg5,
        turnover_yday=row.turnover_yday,
        close_yday=row.close_yday,
        ltp=None,
        momentum=None,
    )


def apply_momentum(hit: ScanHit, ltp: float) -> ScanHit:
    """Fill the live leg: momentum = LTP strictly above yesterday's close."""
    hit.ltp = ltp
    hit.momentum = ltp > hit.close_yday
    return hit


def final_hits(hits: list[ScanHit]) -> list[ScanHit]:
    """Only names passing all three legs, sorted by spike strength."""
    out = [h for h in hits if h.momentum]
    return sorted(out, key=lambda h: h.spike_ratio, reverse=True)
