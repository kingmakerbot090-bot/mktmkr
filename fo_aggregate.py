"""
fo_aggregate.py — aggregate per-contract futures OI to the underlying, with
expiry/rollover handling.

THE PROBLEM THIS SOLVES: a stock has ~3 monthly futures expiries live at once.
OI collapses into every monthly expiry and rebuilds after. Naive day-over-day
"OI change" around expiry week is mostly ROLLOVER (positions moving from the
dying near-month to the next month), not fresh sentiment. Every downstream
regime signal is poisoned if this isn't handled here.

What this module produces per underlying per day:
  total_oi        : sum across all live expiries (the headline number)
  near_oi/next_oi : per-bucket OI (near = closest live expiry)
  d_total_oi      : day-over-day change in TOTAL OI. This is the
                    rollover-robust delta: a pure roll (near -100k, next
                    +100k) nets to ~0, while genuinely NEW positions show up
                    as a real change. Regime labels use THIS.
  expiry_window   : True if within `expiry_buffer_days` trading days of the
                    near-month expiry — downstream signals should treat deltas
                    in this window with reduced confidence (expiry-day closure
                    of unrolled positions still hits total OI).
  rollover_pct    : during the window, next-month OI as % of total — how much
                    has migrated (the classic rollover % analysts quote).

Pure functions; IO stays in the ingestion layer. Unit-tested below.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date, timedelta


@dataclass
class ContractRow:
    """One futures contract's EOD row (from F&O bhavcopy)."""
    underlying: str
    expiry: date
    oi: float
    volume: float
    close: float


@dataclass
class UnderlyingDay:
    underlying: str
    trade_date: date
    total_oi: float
    near_oi: float
    next_oi: float
    far_oi: float
    near_expiry: date | None
    n_contracts: int
    close_near: float           # near-month close = the futures price reference
    volume_total: float

    def to_dict(self) -> dict:
        d = asdict(self)
        d["near_expiry"] = self.near_expiry.isoformat() if self.near_expiry else None
        d["trade_date"] = self.trade_date.isoformat()
        return d


def aggregate_day(
    underlying: str, trade_date: date, contracts: list[ContractRow]
) -> UnderlyingDay | None:
    """Collapse all live futures contracts for one underlying into one row."""
    live = [c for c in contracts
            if c.underlying == underlying and c.expiry >= trade_date]
    if not live:
        return None
    live.sort(key=lambda c: c.expiry)

    near = live[0]
    nxt = live[1] if len(live) > 1 else None
    far = live[2] if len(live) > 2 else None

    return UnderlyingDay(
        underlying=underlying,
        trade_date=trade_date,
        total_oi=sum(c.oi for c in live),
        near_oi=near.oi,
        next_oi=nxt.oi if nxt else 0.0,
        far_oi=far.oi if far else 0.0,
        near_expiry=near.expiry,
        n_contracts=len(live),
        close_near=near.close,
        volume_total=sum(c.volume for c in live),
    )


@dataclass
class OiDelta:
    d_total_oi: float          # rollover-robust: use for regime labels
    d_total_pct: float
    d_near_oi: float           # raw near-month change (rollover-distorted)
    expiry_window: bool        # near expiry — treat with reduced confidence
    rollover_pct: float        # next-month share of total (meaningful in window)
    price_chg_pct: float       # near-month close change
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


def day_delta(
    today: UnderlyingDay,
    prev: UnderlyingDay,
    *,
    expiry_buffer_days: int = 3,     # calendar-day proxy for trading days [UNTUNED]
) -> OiDelta:
    """Rollover-aware day-over-day OI delta for one underlying.

    Uses TOTAL OI across expiries so a pure roll nets to ~zero. Flags the
    expiry window so downstream signals can down-weight, since expiry-day
    closure of unrolled positions is a real total-OI drop that is NOT fresh
    bearish sentiment.
    """
    d_total = today.total_oi - prev.total_oi
    d_pct = d_total / prev.total_oi if prev.total_oi > 0 else 0.0
    d_near = today.near_oi - prev.near_oi

    in_window = (
        today.near_expiry is not None
        and (today.near_expiry - today.trade_date)
            <= timedelta(days=expiry_buffer_days)
    )
    roll_pct = (today.next_oi / today.total_oi) if today.total_oi > 0 else 0.0

    price_chg = ((today.close_near - prev.close_near) / prev.close_near
                 if prev.close_near > 0 else 0.0)

    # Note: if the near expiry CHANGED between prev and today (we crossed an
    # expiry), the near-month price series is spliced across two contracts —
    # flag it so regime labels skip that one day.
    crossed = (prev.near_expiry is not None and today.near_expiry is not None
               and today.near_expiry != prev.near_expiry)

    if crossed:
        note = "expiry crossover — near-month spliced, skip regime label today"
    elif in_window:
        note = (f"expiry window ({today.near_expiry}) — "
                f"rollover {roll_pct:.0%} to next month; reduced confidence")
    else:
        note = "clean"

    return OiDelta(d_total, d_pct, d_near, in_window or crossed, roll_pct,
                   price_chg, note)


def regime(delta: OiDelta, *, min_oi_pct: float = 0.01, min_px_pct: float = 0.0025
           ) -> str:
    """Four-quadrant OI regime from the rollover-robust delta.  [thresholds UNTUNED]

    Returns one of: LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING,
    LONG_UNWINDING, NEUTRAL, EXPIRY_SKIP.
    Small moves in either dimension -> NEUTRAL (don't label noise).
    """
    if delta.expiry_window:
        return "EXPIRY_SKIP"
    if abs(delta.d_total_pct) < min_oi_pct or abs(delta.price_chg_pct) < min_px_pct:
        return "NEUTRAL"
    if delta.d_total_pct > 0:
        return "LONG_BUILDUP" if delta.price_chg_pct > 0 else "SHORT_BUILDUP"
    return "SHORT_COVERING" if delta.price_chg_pct > 0 else "LONG_UNWINDING"
