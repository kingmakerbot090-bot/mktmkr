"""
bid_stack_agent.py — wire the bid-stacking detector into the tick path (Phase 2).

Stateful glue around the PURE detector (bid_stacking.py) and the liquidity
context (liquidity_ctx.py). Kept separate from ticker.py so it's unit-testable
without a live KiteTicker.

Per tick:
  1. feed the liquidity provider's executed-qty buffer (observe),
  2. snap = aggregate_depth(tick); liq = provider.context(symbol),
  3. res = assess_bid_stacking(snap, liq),
  4. if res.fired: LOG EVERY fired eval to the alerts table (audit trail),
  5. notify (console / dashboard) only if the PER-SYMBOL COOLDOWN is up OR
     severity escalated materially above the last notified alert.

The cooldown gates NOTIFICATION only — the audit record is always written.
Thresholds are UNTUNED placeholders.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import db
from bid_stacking import aggregate_depth, assess_bid_stacking

# UNTUNED placeholders
COOLDOWN_S = 120.0       # min seconds between user-facing alerts per symbol
ESCALATION_MULT = 1.5    # severity must jump >= this x last alert to re-fire early
PAIR_WINDOW_S = 30.0     # watch this long after a fire for persist-vs-pull


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class BidStackDetector:
    """Evaluates bid-stacking per tick; logs every fire, rate-limits notifications."""

    def __init__(
        self,
        liquidity,
        *,
        cooldown_s: float = COOLDOWN_S,
        escalation_mult: float = ESCALATION_MULT,
        pair_window_s: float = PAIR_WINDOW_S,
        notifier=None,
        qty_mult: float | None = None,
        bidder_mult: float | None = None,
    ) -> None:
        self.liquidity = liquidity
        self.cooldown_s = cooldown_s
        self.escalation_mult = escalation_mult
        self.pair_window_s = pair_window_s
        self.notifier = notifier  # pluggable sink for fire/resolution events
        # optional threshold overrides (else bid_stacking defaults)
        self._kw = {}
        if qty_mult is not None:
            self._kw["qty_mult"] = qty_mult
        if bidder_mult is not None:
            self._kw["bidder_mult"] = bidder_mult
        self._last_ts: dict[str, float] = {}    # last NOTIFIED ts per symbol
        self._last_sev: dict[str, float] = {}   # last NOTIFIED severity per symbol
        self._pending: dict[str, dict] = {}     # open persist-vs-pull pairings

    def process_tick(self, tick, symbol, conn, *, now=None, temporal_flags=None,
                     on_alert=None):
        """Evaluate one tick. Returns (BidStackResult, notified: bool).

        ``now`` (epoch seconds) is injectable for deterministic tests.
        ``temporal_flags`` is this tick's obi temporal verdict (e.g.
        ['stack_then_pull']); used to resolve open persist-vs-pull pairings.
        """
        ts = time.time() if now is None else float(now)
        volume = tick.get("volume_traded", tick.get("volume"))
        if symbol:
            self.liquidity.observe(symbol, ts, volume)

        snap = aggregate_depth(tick)
        liq = self.liquidity.context(symbol, conn)
        res = assess_bid_stacking(snap, liq, **self._kw)

        # resolve any open pairing for this symbol EVERY tick — a pull shows up
        # on a later tick where the stack no longer fires.
        self._resolve_pairing(symbol, ts, temporal_flags, conn)

        if not res.fired:
            return res, False

        # 1) audit: every fired eval is logged, regardless of cooldown
        db.insert_bid_stack_alert(
            {
                "ts": _iso(ts),
                "symbol": symbol,
                "instrument_token": tick.get("instrument_token"),
                "message": res.reason,
                "severity": res.severity,
                "qty_ratio": res.qty_ratio,
                "bidder_ratio": res.bidder_ratio,
                "is_thin": int(res.is_thin),
                "demand_not_transacting": int(res.demand_not_transacting),
            },
            conn,
        )

        # 2) notification gate: cooldown elapsed OR severity escalated
        last_ts = self._last_ts.get(symbol)
        last_sev = self._last_sev.get(symbol, 0.0)
        elapsed_ok = last_ts is None or (ts - last_ts) > self.cooldown_s
        escalated = last_ts is not None and res.severity >= last_sev * self.escalation_mult
        notify = elapsed_ok or escalated

        if notify:
            self._last_ts[symbol] = ts
            self._last_sev[symbol] = res.severity
            # open (or refresh) a persist-vs-pull pairing to confirm this alert
            self._pending[symbol] = {"deadline": ts + self.pair_window_s,
                                     "severity": res.severity}
            if on_alert is not None:
                on_alert(res)
            if self.notifier is not None:
                self.notifier.notify({
                    "kind": "fire", "symbol": symbol, "severity": res.severity,
                    "message": res.reason, "tag": None,
                })
        return res, notify

    def _resolve_pairing(self, symbol, ts, temporal_flags, conn) -> str | None:
        """Tag an open pairing 'pulled' (spoof-like) or 'persisted'.

        Pulled wins as soon as the temporal layer reports stack_then_pull within
        the window; otherwise, surviving to the deadline => persisted. Writes a
        resolution row (the dashboard's pollable record) and notifies.
        """
        pending = self._pending.get(symbol)
        if not pending:
            return None
        pulled = bool(temporal_flags) and "stack_then_pull" in temporal_flags
        if pulled:
            tag = "pulled"
            msg = (f"{symbol}: bid-stack PULLED within {self.pair_window_s:g}s "
                   f"— possible spoof/layering")
        elif ts >= pending["deadline"]:
            tag = "persisted"
            msg = (f"{symbol}: bid-stack PERSISTED {self.pair_window_s:g}s "
                   f"— sustained one-sided demand")
        else:
            return None  # still within window, no decisive signal yet

        db.insert_bid_stack_alert(
            {
                "ts": _iso(ts), "symbol": symbol, "message": msg,
                "severity": pending["severity"], "stack_tag": tag,
                "alert_type": "bid_stack_resolution",
            },
            conn,
        )
        if self.notifier is not None:
            self.notifier.notify({
                "kind": "resolved", "symbol": symbol, "tag": tag,
                "severity": pending["severity"], "message": msg,
            })
        del self._pending[symbol]
        return tag
