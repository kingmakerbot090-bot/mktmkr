"""
alerts.py — blend the live depth signals, log every tick, alert on threshold.

Per CLAUDE.md we log every tick to SQLite (for backtesting) and raise an alert
when the live composite crosses a threshold. The composite leans on
bidder_divergence (the CORE signal) more than raw quantity imbalance.

An alert means "unusual accumulation pressure worth watching" — never
"manipulation confirmed," never "buy."

Public API:
    live_composite(obi, bidder_div, weights) -> float       # pure
    process_tick(tick, symbol, conn, ...) -> dict           # logs tick (+alert)
"""

from __future__ import annotations

import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

import db
import obi

# bidder_divergence (CORE) weighted above quantity imbalance. Tuned in Phase 4.
LIVE_WEIGHTS: dict[str, float] = {"obi": 0.35, "bidder_div": 0.65}

# Composite ranges [-1, 1]; positive = bid-heavy. Fire when demand pressure is
# clearly one-sided. UNTUNED placeholder — raised from 0.45 after the first live
# session, where 0.45 fired constantly on banks/financials whose books are
# naturally lopsided (noise). Calibrate against real observation.
ALERT_THRESHOLD = 0.60

# Per-symbol, per-reason alert cooldown (seconds). A one-sided book re-crosses
# the composite threshold every tick; without this the feed floods. UNTUNED.
ALERT_COOLDOWN_SEC = 60

# Temporal-pattern thresholds — deliberately INTERPRETABLE and conservative.
# Live depth cannot be backtested (Kite has no historical order book), so these
# are observation-tuned heuristics, not data-calibrated weights. Flag, never
# conclude.
PERSIST_MIN = 0.6        # >=60% of recent ticks one-sided in the book
WITHDRAW_MIN = 0.5       # >=50% of stacked depth pulled in a single tick
FLICKER_MIN = 1.0        # order count churns >=100% of its level per tick
MIN_TEMPORAL_TICKS = 5   # need this much history before temporal flags mean much

# Human-readable text for each temporal flag (shown in alerts).
_FLAG_TEXT = {
    "stack_then_pull": "stacked bid then pulled it (spoof/layering-like)",
    "order_flicker": "rapid order add/cancel (quote-stuffing-like)",
    "composite": "sustained one-sided depth pressure",
}


class AlertCooldown:
    """Per-(symbol, reason) rate limiter so an alert can't fire every tick.

    A sustained one-sided book re-crosses the composite threshold on every tick;
    the cooldown collapses that to one alert per ``seconds``. Keying by REASON
    (not just symbol) means a rare, specific temporal flag (e.g. stack_then_pull)
    is never swallowed by composite-pressure spam on the same name. ``clock`` is
    injectable for deterministic tests.
    """

    def __init__(self, seconds: float = ALERT_COOLDOWN_SEC, clock=time.time) -> None:
        self.seconds = seconds
        self.clock = clock
        self._last: dict[tuple, float] = {}

    def ready(self, symbol: object, reason: str) -> bool:
        """True (and arms the cooldown) if this (symbol, reason) may alert now."""
        now = self.clock()
        key = (symbol, reason)
        last = self._last.get(key)
        if last is None or (now - last) >= self.seconds:
            self._last[key] = now
            return True
        return False


class TemporalDepthTracker:
    """Per-instrument rolling window of depth snapshots -> temporal features.

    The only stateful piece of the live layer. Holds the last ``window`` snapshots
    per instrument_token and, on each new tick, returns the temporal features
    computed over that window (the actual math lives in obi, pure).
    """

    def __init__(self, window: int = 20, eps: float = 0.1) -> None:
        self.window = window
        self.eps = eps
        self._hist: dict[int, deque] = {}

    def update(self, feats: Mapping[str, Any]) -> dict[str, Any]:
        token = feats.get("instrument_token")
        dq = self._hist.get(token)
        if dq is None:
            dq = deque(maxlen=self.window)
            self._hist[token] = dq
        dq.append(feats)
        return obi.temporal_features(list(dq), self.eps)


def temporal_verdict(
    tf: Mapping[str, Any],
    *,
    persist_min: float = PERSIST_MIN,
    withdraw_min: float = WITHDRAW_MIN,
    flicker_min: float = FLICKER_MIN,
) -> list[str]:
    """Interpretable temporal flags from a temporal_features() dict.

    Two transparent patterns (no opaque score — live can't be calibrated):
      - stack_then_pull: a persistently one-sided book that then suddenly
        withdrew most of its depth (classic spoof/layering tell).
      - order_flicker: order count churning faster than its own level (rapid
        add/cancel / quote-stuffing).
    Returns the flags that fired (possibly empty).
    """
    flags: list[str] = []
    if tf.get("n", 0) < MIN_TEMPORAL_TICKS:
        return flags
    if (tf["bidder_div_persistence"] >= persist_min
            and tf["max_bid_withdrawal"] >= withdraw_min):
        flags.append("stack_then_pull")
    if tf["bid_orders_flicker"] >= flicker_min:
        flags.append("order_flicker")
    return flags


def live_composite(
    obi_value: float,
    bidder_div: float,
    weights: dict[str, float] = LIVE_WEIGHTS,
) -> float:
    """Weighted blend of the two live signals into one score. Pure."""
    return weights["obi"] * obi_value + weights["bidder_div"] * bidder_div


def _tick_timestamp(tick: Mapping[str, Any]) -> str:
    """ISO timestamp for a tick: prefer the exchange's, else now (UTC)."""
    ts = tick.get("exchange_timestamp") or tick.get("timestamp")
    if isinstance(ts, datetime):
        return ts.isoformat()
    if isinstance(ts, str) and ts:
        return ts
    return datetime.now(timezone.utc).isoformat()


def process_tick(
    tick: Mapping[str, Any],
    symbol: str | None,
    conn: sqlite3.Connection,
    *,
    threshold: float = ALERT_THRESHOLD,
    weights: dict[str, float] = LIVE_WEIGHTS,
    log_ticks: bool = True,
    tracker: "TemporalDepthTracker | None" = None,
    cooldown: "AlertCooldown | None" = None,
    on_alert: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """Score one tick, log it, and alert on snapshot pressure OR temporal flags.

    If a ``tracker`` is supplied, the tick is folded into that instrument's
    rolling window and temporal patterns (spoof/layering, quote flicker) are
    evaluated too — these are what actually catch real-time manipulation, vs the
    single-snapshot composite which only sees instantaneous imbalance.

    Every tick is still logged; only the ALERT is rate-limited. If a ``cooldown``
    is supplied, each candidate reason must clear its per-(symbol, reason) timer
    to fire — so a one-sided book doesn't alert every tick, yet a distinct
    temporal flag is never suppressed by composite-pressure spam.

    Writes use the caller's ``conn`` but do NOT commit — the caller commits once
    per tick batch. Returns a summary dict (also handy for a live console line).
    """
    feats = obi.depth_features(tick)
    composite = live_composite(feats["obi"], feats["bidder_div"], weights)
    ts = _tick_timestamp(tick)

    tf = tracker.update(feats) if tracker is not None else None
    flags = temporal_verdict(tf) if tf else []

    if log_ticks:
        row = {"ts": ts, "symbol": symbol, **feats}
        if tf:
            row.update({
                "bidder_div_persistence": tf["bidder_div_persistence"],
                "bid_qty_flicker": tf["bid_qty_flicker"],
                "bid_orders_flicker": tf["bid_orders_flicker"],
                "max_bid_withdrawal": tf["max_bid_withdrawal"],
                "temporal_flags": ",".join(flags) if flags else None,
            })
        db.insert_tick(row, conn)

    # an alert can fire from instantaneous pressure, temporal patterns, or both
    candidate_reasons = list(flags)
    if composite >= threshold:
        candidate_reasons.append("composite")
    # rate-limit per (symbol, reason): a reason only fires if its cooldown is up
    cd_key = symbol if symbol is not None else feats["instrument_token"]
    if cooldown is not None:
        reasons = [r for r in candidate_reasons if cooldown.ready(cd_key, r)]
    else:
        reasons = candidate_reasons
    alerted = bool(reasons)

    summary = {
        "ts": ts,
        "symbol": symbol,
        "instrument_token": feats["instrument_token"],
        "last_price": feats["last_price"],
        "obi": feats["obi"],
        "bidder_div": feats["bidder_div"],
        "composite": composite,
        "temporal_flags": flags,
        "temporal": tf,
        "alerted": alerted,
    }

    if alerted:
        why = "; ".join(_FLAG_TEXT.get(r, r) for r in reasons)
        message = (
            f"{symbol or feats['instrument_token']}: live depth alert — {why} "
            f"(obi={feats['obi']:.2f}, bidder_div={feats['bidder_div']:.2f}, "
            f"composite={composite:.2f}) — worth watching, not conclusive"
        )
        db.insert_alert(
            {
                "ts": ts,
                "symbol": symbol,
                "instrument_token": feats["instrument_token"],
                "composite": composite,
                "message": message,
            },
            conn,
        )
        summary["message"] = message
        if on_alert is not None:
            on_alert(summary)

    return summary


def _demo() -> None:
    """Replay a synthetic spoof through the temporal layer — no Kite, no market.

    Simulates one instrument: a stacked bid wall held for several ticks, then
    yanked in a single tick (classic stack-then-pull), and shows the temporal
    layer firing where a single-snapshot view would not.
    """
    conn = db.connect(":memory:")
    db.init_db(conn)
    tracker = TemporalDepthTracker()

    def tick(bid, sell):
        return {"instrument_token": 1, "last_price": 100.0, "volume_traded": 0,
                "depth": {"buy": [{"quantity": q, "orders": o} for q, o in bid],
                          "sell": [{"quantity": q, "orders": o} for q, o in sell]}}

    seq = [("stack", tick([(500, 20), (500, 20)], [(120, 3), (80, 2)]))] * 7
    seq += [("PULL", tick([(20, 1)], [(120, 3), (80, 2)]))]

    print("tick  bidder_div  persistence  max_withdrawal  flags")
    for i, (lbl, t) in enumerate(seq, 1):
        s = process_tick(t, "DEMO", conn, tracker=tracker)
        tf = s["temporal"] or {}
        print(f"{i:>2} {lbl:<6} {s['bidder_div']:+.2f}      "
              f"{tf.get('bidder_div_persistence', 0):.2f}         "
              f"{tf.get('max_bid_withdrawal', 0):.2f}      "
              f"{','.join(s['temporal_flags']) or '-'}")
    print("\nThe snapshot composite alone never flags the pull; the temporal "
          "layer catches 'stack_then_pull' on the withdrawal tick.")
    conn.close()


if __name__ == "__main__":
    _demo()
