"""
scan_universe.py — rank the NSE mid/small-cap universe for accumulation.

End-to-end EOD screen, no Kite token needed (all data from NSE):
    midcap150 + smallcap250 (≈400)   -> universe.midsmall_cap_universe()
    ~1y daily bhavcopy (OHLCV + deliv) -> backtest.populate_from_bhavcopy()
    EOD signals + composite            -> rank.rank_universe()
    top-N watchlist                    -> scores table + watchlist.csv

The output is a SCREEN — "unusual accumulation worth watching," never a buy
list (CLAUDE.md). A current watchlist's signals only use the last ~20–30
trading days; the longer pull just banks history for future re-runs/backtests.

Run:
    python scan_universe.py                 # full 1-year pull, then rank
    python scan_universe.py --quick         # only ~45 trading days (same watchlist, faster)
    python scan_universe.py --no-fetch      # rank whatever is already stored
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta

# Windows consoles default to cp1252 and choke on non-ASCII; force UTF-8 so
# progress output never crashes the run.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

import db
import rank
import universe
from backtest import populate_from_bhavcopy
from bhavcopy import latest_trading_day

DISPLAY_COLS = ["rank", "symbol", "volume_z", "delivery_jump",
                "pv_divergence", "composite"]


def run(*, days: int = 365, top_n: int = 50, fetch: bool = True,
        pause: float = 0.25, show: int = 25) -> None:
    conn = db.connect()
    db.init_db(conn)

    symbols = universe.midsmall_cap_universe()
    print(f"Universe: {len(symbols)} mid/small-cap names "
          f"(Nifty Midcap 150 + Smallcap 250)")

    if fetch:
        to = latest_trading_day()
        frm = to - timedelta(days=days)
        print(f"Fetching bhavcopy {frm} -> {to} "
              f"(~{days} calendar days; one file/day, holidays skipped)...")
        populate_from_bhavcopy(symbols, frm, to, conn, pause=pause,
                               progress_every=20)

    target = db.latest_candle_date(conn)
    if target is None:
        print("No candles stored — nothing to rank. (Did the fetch run?)")
        return

    n_symbols = conn.execute(
        "SELECT COUNT(DISTINCT symbol) FROM candles"
    ).fetchone()[0]
    print(f"\nRanking {n_symbols} symbols for {target}...")
    res = rank.rank_universe(conn, target_date=target, top_n=top_n)

    out_path = db.DB_PATH.parent / "watchlist.csv"
    res.to_csv(out_path, index=False)

    print(f"\nTop {show} accumulation candidates for {target} "
          f"(screen, not a buy list):")
    print(res[DISPLAY_COLS].head(show).to_string(index=False))
    print(f"\nFull ranking ({len(res)} names) written to {out_path.name}; "
          f"top {top_n} saved to the scores (watchlist) table.")
    conn.close()


def main() -> None:
    p = argparse.ArgumentParser(description="Rank NSE mid/small caps for accumulation.")
    p.add_argument("--days", type=int, default=365,
                   help="calendar days of history to pull (default 365)")
    p.add_argument("--quick", action="store_true",
                   help="shortcut for --days 65 (same current watchlist, faster)")
    p.add_argument("--top", type=int, default=50, help="watchlist size (default 50)")
    p.add_argument("--show", type=int, default=25, help="rows to print (default 25)")
    p.add_argument("--no-fetch", action="store_true",
                   help="skip the bhavcopy pull; rank already-stored candles")
    p.add_argument("--pause", type=float, default=0.25,
                   help="seconds between bhavcopy fetches (default 0.25)")
    args = p.parse_args()

    run(days=65 if args.quick else args.days, top_n=args.top,
        fetch=not args.no_fetch, pause=args.pause, show=args.show)


if __name__ == "__main__":
    main()
