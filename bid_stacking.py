"""
bid_stacking.py — detect a book stacked with buyers >> sellers on a THIN name.

Built from BID_STACKING_ALERT_MVP spec. PURE functions; the live wiring (tick
path, cooldown, brain hook) lives elsewhere and calls these entry points:
    aggregate_depth(tick) -> DepthSnapshot
    assess_bid_stacking(snap, liq, ...) -> BidStackResult

Fires ONLY when all three legs hold (never on bid dominance alone — that's just
ordinary demand on a liquid name):
    1. bid_qty    >= qty_mult    * ask_qty       (default 3.0x)
    2. bid_orders >= bidder_mult * ask_orders    (default 2.5x  — "more buyers")
    3. the name is THIN                          (liq.is_thin, ADV turnover gate)

Severity is boosted when the book is stacked but little is actually executing
(displayed/spoof-like demand) — liq.recent_executed_qty tiny vs displayed bid_qty.

A snapshot cannot tell real demand from displayed demand, so callers MUST pair a
fire with the temporal persistence / stack_then_pull tags before treating it as
strong (depth can't be backtested). All thresholds are UNTUNED placeholders.
"""

from __future__ import annotations

from dataclasses import dataclass

import obi  # reuse the tested 5-level depth aggregation

# --- UNTUNED placeholder thresholds (calibrate on real live observation) ---
QTY_MULT = 3.0          # bid_qty / ask_qty must be >= this
BIDDER_MULT = 2.5       # bid_orders / ask_orders must be >= this
EXEC_FLOOR_FRAC = 0.05  # executed < this * displayed bid_qty => "not transacting"
_RATIO_CAP = 999.0      # sentinel for divide-by-zero (one side empty)
_SEVERITY_CAP = 5.0     # cap each ratio's contribution so severity stays bounded


@dataclass
class DepthSnapshot:
    """5-level aggregate of one tick's order book."""
    bid_qty: int
    ask_qty: int
    bid_orders: int
    ask_orders: int


@dataclass
class BidStackResult:
    symbol: str | None
    fired: bool
    qty_ratio: float
    bidder_ratio: float
    severity: float
    reason: str
    is_thin: bool
    demand_not_transacting: bool


def aggregate_depth(tick) -> DepthSnapshot:
    """Aggregate a full-mode tick's depth into bid/ask qty + order counts."""
    f = obi.depth_features(tick)
    return DepthSnapshot(
        bid_qty=int(f["total_bid_qty"] or 0),
        ask_qty=int(f["total_ask_qty"] or 0),
        bid_orders=int(f["bid_orders"] or 0),
        ask_orders=int(f["ask_orders"] or 0),
    )


def _ratio(numer: float, denom: float) -> float:
    """numer/denom, capped sentinel when denom is 0 (one-sided book)."""
    if denom > 0:
        return numer / denom
    return _RATIO_CAP if numer > 0 else 0.0


def assess_bid_stacking(
    snap: DepthSnapshot,
    liq,
    *,
    qty_mult: float = QTY_MULT,
    bidder_mult: float = BIDDER_MULT,
    exec_floor_frac: float = EXEC_FLOOR_FRAC,
) -> BidStackResult:
    """Evaluate the bid-stacking signal for one snapshot + liquidity context.

    ``liq`` is duck-typed: needs ``.is_thin`` (bool), ``.recent_executed_qty``
    (float) and optionally ``.symbol``. Returns a full result whether or not it
    fired (the caller logs every evaluation; the cooldown only gates the alert).
    """
    qty_ratio = _ratio(snap.bid_qty, snap.ask_qty)
    bidder_ratio = _ratio(snap.bid_orders, snap.ask_orders)
    is_thin = bool(getattr(liq, "is_thin", False))
    executed = float(getattr(liq, "recent_executed_qty", 0.0) or 0.0)
    symbol = getattr(liq, "symbol", None)

    # stacked but barely transacting -> displayed/spoof-like demand
    demand_not_transacting = snap.bid_qty > 0 and executed < exec_floor_frac * snap.bid_qty

    legs = {
        "qty": qty_ratio >= qty_mult,
        "bidders": bidder_ratio >= bidder_mult,
        "thin": is_thin,
    }
    fired = all(legs.values())

    if fired:
        base = (min(qty_ratio / qty_mult, _SEVERITY_CAP)
                * min(bidder_ratio / bidder_mult, _SEVERITY_CAP))
        severity = round(base * (1.5 if demand_not_transacting else 1.0), 2)
        reason = (f"bid stack {qty_ratio:.1f}x qty / {bidder_ratio:.1f}x bidders "
                  f"on thin name")
        if demand_not_transacting:
            reason += "; little executing (displayed-only?)"
    else:
        severity = 0.0
        missing = [k for k, ok in legs.items() if not ok]
        reason = "no fire (failed: " + ", ".join(missing) + ")"

    return BidStackResult(
        symbol=symbol,
        fired=fired,
        qty_ratio=round(qty_ratio, 2),
        bidder_ratio=round(bidder_ratio, 2),
        severity=severity,
        reason=reason,
        is_thin=is_thin,
        demand_not_transacting=demand_not_transacting,
    )
