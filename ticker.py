"""
ticker.py — stream live 5-level depth for the watchlist, score every tick.

Wires KiteTicker (`full` mode) to the live signal pipeline:
    watchlist symbols  → universe.resolve_tokens → subscribe in FULL mode
    each tick          → alerts.process_tick → log to SQLite (+ alert on cross)
                       → one console line per tick

Per CLAUDE.md we stream ONLY the daily watchlist (20–50 names), never the whole
universe, and `full` mode is what carries the 5-level depth (qty + order count).

Run it:
    python ticker.py            # auth → resolve today's watchlist → stream live

Needs a live Kite token (you'll be prompted) AND an open market — outside market
hours the socket connects but no depth flows.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Mapping

from kiteconnect import KiteTicker

import alerts
import db
import universe
from bid_stack_agent import BidStackDetector
from brain.confirm import ConfirmationEngine
from liquidity_ctx import LiquidityProvider
from notify import ConsoleNotifier


def watchlist_symbols(conn: sqlite3.Connection, target_date: str | None = None) -> list[str]:
    """Symbols on the most recent watchlist (scores table), best rank first."""
    target_date = target_date or _latest_score_date(conn)
    if target_date is None:
        return []
    rows = conn.execute(
        "SELECT symbol FROM scores WHERE date = ? ORDER BY rank", (target_date,)
    ).fetchall()
    return [r[0] for r in rows]


def _latest_score_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(date) AS d FROM scores").fetchone()
    return row[0] if row and row[0] else None


class DepthMonitor:
    """Subscribe a watchlist in full mode and route every tick to the pipeline."""

    def __init__(
        self,
        kite,
        token_to_symbol: Mapping[int, str],
        conn: sqlite3.Connection,
        *,
        threshold: float = alerts.ALERT_THRESHOLD,
        weights: dict[str, float] = alerts.LIVE_WEIGHTS,
        log_ticks: bool = True,
    ) -> None:
        self.token_to_symbol = dict(token_to_symbol)
        self.tokens = list(self.token_to_symbol)
        self.conn = conn
        self.threshold = threshold
        self.weights = weights
        self.log_ticks = log_ticks
        # one tracker for the whole watchlist; it keys snapshots by token
        self.tracker = alerts.TemporalDepthTracker()
        # rate-limit alerts per (symbol, reason) so one-sided books don't flood
        self.cooldown = alerts.AlertCooldown()
        # bid-stacking detector: thin-name buyer-stacking, own cooldown + audit,
        # console notifications (pluggable — swap for Telegram/email later)
        self.bidstack = BidStackDetector(LiquidityProvider(), notifier=ConsoleNotifier())
        # brain confirmation: escalates WATCHING -> FLAGGED on sustained pressure
        self.confirm = ConfirmationEngine()
        # KiteConnect exposes both after auth; KiteTicker re-auths with them.
        self.kws = KiteTicker(kite.api_key, kite.access_token)
        self.kws.on_connect = self._on_connect
        self.kws.on_ticks = self._on_ticks
        self.kws.on_close = self._on_close

    def _on_connect(self, ws, response) -> None:  # noqa: ANN001 (kite callback)
        ws.subscribe(self.tokens)
        ws.set_mode(ws.MODE_FULL, self.tokens)  # FULL = 5-level depth + orders
        print(f"[ticker] subscribed {len(self.tokens)} names in FULL mode")

    def _on_ticks(self, ws, ticks) -> None:  # noqa: ANN001 (kite callback)
        for tick in ticks:
            symbol = self.token_to_symbol.get(tick.get("instrument_token"))
            summary = alerts.process_tick(
                tick,
                symbol,
                self.conn,
                threshold=self.threshold,
                weights=self.weights,
                log_ticks=self.log_ticks,
                tracker=self.tracker,
                cooldown=self.cooldown,
                on_alert=self._print_alert,
            )
            self._print_tick(summary)
            # independent bid-stacking evaluation (thin-name buyer stacking),
            # paired with the temporal verdict to tag persisted vs pulled
            bs_res, _ = self.bidstack.process_tick(
                tick, symbol, self.conn,
                temporal_flags=summary.get("temporal_flags"),
                on_alert=self._print_bidstack,
            )
            # brain confirmation: route live pressure to WATCHING stocks only
            # (no-op for anything not already gated by EOD into the lifecycle)
            confirmed = bool(summary.get("alerted")) or bs_res.fired
            if confirmed:
                evidence = {
                    "obi": summary["obi"], "bidder_div": summary["bidder_div"],
                    "composite": summary["composite"],
                    "temporal_flags": summary.get("temporal_flags"),
                    "bid_stack_severity": bs_res.severity if bs_res.fired else None,
                }
                self.confirm.observe_tick(
                    symbol, time.time(), True, evidence, self.conn,
                    on_flag=self._print_flag,
                )
        # commit once per batch, not per tick (see alerts.process_tick)
        self.conn.commit()

    def _on_close(self, ws, code, reason) -> None:  # noqa: ANN001 (kite callback)
        print(f"[ticker] socket closed ({code}): {reason}")

    @staticmethod
    def _print_tick(s: Mapping) -> None:
        flags = s.get("temporal_flags") or []
        tag = f"  *** {'+'.join(flags) or 'ALERT'} ***" if s.get("alerted") else ""
        name = s.get("symbol") or s.get("instrument_token")
        print(
            f"{name:<14} ltp={s['last_price']!s:>9} "
            f"obi={s['obi']:+.2f} bidder_div={s['bidder_div']:+.2f} "
            f"composite={s['composite']:+.2f}{tag}"
        )

    @staticmethod
    def _print_alert(s: Mapping) -> None:
        print(f"  >> {s['message']}")

    @staticmethod
    def _print_bidstack(res) -> None:
        print(f"  >> BID-STACK [{res.symbol}] sev={res.severity} {res.reason}")

    @staticmethod
    def _print_flag(symbol, evidence) -> None:
        print(f"  >> BRAIN: {symbol} WATCHING -> FLAGGED (sustained live confirmation) "
              f"{evidence.get('confirm_ticks')} ticks / {evidence.get('confirm_span_s')}s")

    def start(self) -> None:
        """Connect and block, streaming until interrupted (Ctrl-C)."""
        print(f"[ticker] connecting… ({len(self.tokens)} names)")
        self.kws.connect()


def main() -> None:
    """Auth → resolve today's watchlist → stream. The live entry point."""
    from auth import get_kite  # local import: auth runs interactive login

    conn = db.connect()
    db.init_db(conn)

    symbols = watchlist_symbols(conn)
    if not symbols:
        print(
            "No watchlist found in the scores table. Run the EOD scanner "
            "(rank.py) on stored candles first to produce one."
        )
        return

    kite = get_kite()  # <-- first call that needs Kite (prompts login if stale)
    token_map = universe.resolve_tokens(kite, symbols)
    if not token_map:
        print("None of the watchlist symbols resolved to instrument tokens.")
        return

    token_to_symbol = {tok: sym for sym, tok in token_map.items()}
    print(f"[ticker] streaming {len(token_to_symbol)} of {len(symbols)} watchlist names")
    DepthMonitor(kite, token_to_symbol, conn).start()


if __name__ == "__main__":
    main()
