"""
obi.py — live order-book imbalance + bidder divergence, per tick (pure fns).

These consume a single KiteTicker `full`-mode tick. In full mode each tick
carries 5-level market depth as:
    tick["depth"] = {
        "buy":  [{"price":.., "quantity":.., "orders":..}, ... x5],
        "sell": [{"price":.., "quantity":.., "orders":..}, ... x5],
    }
The per-level `orders` count is the key thing Kite gives us that nothing else
does — it's our "number of bidders" signal (CLAUDE.md). There is no per-order
breakdown beyond that count.

Signals (both in [-1, 1], positive = bid/demand side heavier):
    order_book_imbalance  (bid_qty   − ask_qty)   / (bid_qty   + ask_qty)
    bidder_divergence     (bid_orders − ask_orders)/ (bid_orders + ask_orders)

bidder_divergence is the CORE live signal: many small bid orders stacking up
(demand-creation) shows here even when quantity imbalance looks ordinary.

All functions are pure and tolerate missing/short/empty depth (→ 0.0).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def _sum_qty_orders(levels: Sequence[Mapping[str, Any]] | None) -> tuple[int, int]:
    """Total quantity and total order-count across depth levels."""
    if not levels:
        return 0, 0
    qty = sum(int(lvl.get("quantity", 0) or 0) for lvl in levels)
    orders = sum(int(lvl.get("orders", 0) or 0) for lvl in levels)
    return qty, orders


def _imbalance(bid: float, ask: float) -> float:
    """Normalized imbalance in [-1, 1]; 0 when both sides are empty."""
    total = bid + ask
    return (bid - ask) / total if total else 0.0


def order_book_imbalance(depth: Mapping[str, Any] | None) -> float:
    """(bid_qty − ask_qty) / (bid_qty + ask_qty) over the 5 levels."""
    depth = depth or {}
    bid_qty, _ = _sum_qty_orders(depth.get("buy"))
    ask_qty, _ = _sum_qty_orders(depth.get("sell"))
    return _imbalance(bid_qty, ask_qty)


def bidder_divergence(depth: Mapping[str, Any] | None) -> float:
    """(bid_orders − ask_orders) / (bid_orders + ask_orders) over the 5 levels.

    The CORE live signal — divergence in the *number of resting orders*, not
    their size.
    """
    depth = depth or {}
    _, bid_orders = _sum_qty_orders(depth.get("buy"))
    _, ask_orders = _sum_qty_orders(depth.get("sell"))
    return _imbalance(bid_orders, ask_orders)


def depth_features(tick: Mapping[str, Any]) -> dict[str, Any]:
    """Extract storable depth features + the two live signals from one tick.

    Pure. Returns the fields the `ticks` table wants (plus passthrough
    last_price / volume / instrument_token). Robust to ticks that lack a
    `depth` block (e.g. a non-full-mode tick) — those yield zeroed signals.
    """
    depth = tick.get("depth") or {}
    bid_qty, bid_orders = _sum_qty_orders(depth.get("buy"))
    ask_qty, ask_orders = _sum_qty_orders(depth.get("sell"))
    # KiteTicker uses 'volume_traded' in full mode; older payloads use 'volume'.
    volume = tick.get("volume_traded", tick.get("volume"))
    return {
        "instrument_token": tick.get("instrument_token"),
        "last_price": tick.get("last_price"),
        "volume": volume,
        "total_bid_qty": bid_qty,
        "total_ask_qty": ask_qty,
        "bid_orders": bid_orders,
        "ask_orders": ask_orders,
        "obi": _imbalance(bid_qty, ask_qty),
        "bidder_div": _imbalance(bid_orders, ask_orders),
    }


# ---------------------------------------------------------------------------
# Temporal features — manipulation in the book is a pattern OVER TIME (spoofing,
# layering, sudden withdrawal), not a single snapshot. A heavily-weighted
# snapshot just amplifies noise; these turn a SEQUENCE of depth_features()
# snapshots (oldest -> newest) into the dynamics that actually separate
# manufactured demand from a big legitimate order. Pure: the rolling window is
# the caller's job (alerts.TemporalDepthTracker), so these stay unit-testable.
# ---------------------------------------------------------------------------

def _mean(values: Sequence[float | None]) -> float:
    nums = [v for v in values if v is not None]
    return sum(nums) / len(nums) if nums else 0.0


def persistence(values: Sequence[float | None], eps: float = 0.1) -> float:
    """Fraction of ticks with value > eps — how *consistently* one-sided.

    A one-tick imbalance is noise; an imbalance held across most of the window
    is the footprint of someone maintaining a wall of orders. Range [0, 1].
    """
    if not values:
        return 0.0
    return sum(1 for v in values if v is not None and v > eps) / len(values)


def churn_ratio(series: Sequence[float | None]) -> float:
    """Mean absolute tick-to-tick change / mean level — quote 'flicker'.

    High when resting depth keeps appearing and vanishing (rapid add/cancel),
    the signature of quote-stuffing / fleeting orders. 0 for a stable book.
    """
    s = [v for v in series if v is not None]
    if len(s) < 2:
        return 0.0
    mean = sum(s) / len(s)
    if mean == 0:
        return 0.0
    mean_abs_delta = sum(abs(b - a) for a, b in zip(s, s[1:])) / (len(s) - 1)
    return mean_abs_delta / mean


def max_withdrawal(series: Sequence[float | None]) -> float:
    """Largest single-tick relative DROP in a depth series, in [0, 1].

    Captures depth that is suddenly pulled — the 'pull' half of a stack-then-
    pull spoof. 0.5 means half the resting depth vanished in one tick.
    """
    s = [v for v in series if v is not None]
    worst = 0.0
    for a, b in zip(s, s[1:]):
        if a > 0 and b < a:
            worst = max(worst, (a - b) / a)
    return worst


def temporal_features(
    snapshots: Sequence[Mapping[str, Any]], eps: float = 0.1
) -> dict[str, Any]:
    """Temporal depth features from a window of depth_features() snapshots.

    ``snapshots`` is ordered oldest -> newest. Pure. Returns persistence of the
    bid-side order imbalance, quote flicker (qty and order-count), and the worst
    sudden withdrawal on each side — the inputs a temporal verdict reasons over.
    """
    bidder_div = [s.get("bidder_div") for s in snapshots]
    obi = [s.get("obi") for s in snapshots]
    bid_qty = [s.get("total_bid_qty") for s in snapshots]
    ask_qty = [s.get("total_ask_qty") for s in snapshots]
    bid_orders = [s.get("bid_orders") for s in snapshots]
    return {
        "n": len(snapshots),
        "bidder_div_mean": _mean(bidder_div),
        "bidder_div_persistence": persistence(bidder_div, eps),
        "obi_mean": _mean(obi),
        "bid_qty_flicker": churn_ratio(bid_qty),
        "ask_qty_flicker": churn_ratio(ask_qty),
        "bid_orders_flicker": churn_ratio(bid_orders),
        "max_bid_withdrawal": max_withdrawal(bid_qty),
        "max_ask_withdrawal": max_withdrawal(ask_qty),
    }
