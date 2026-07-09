"""
n500/scan.py — the runner. `python -m n500.scan` prints today's final hits.

Ensures an EOD shortlist exists for the latest completed session, then runs the
live momentum stage once (per spec: a scan happens NOW, whenever invoked).
`--watch N` re-polls every N minutes during the session.

    python -m n500.scan                 # one scan now
    python -m n500.scan --watch 5       # re-scan every 5 min
    python -m n500.scan --eod           # force-rebuild the EOD shortlist first
    python -m n500.scan --multiplier 1.5
"""

from __future__ import annotations

import argparse
import sys
import time

from n500.eod_stage import run_eod_stage
from n500.live_stage import run_live_stage
from n500.store import latest_shortlist_date

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass


def _ensure_shortlist(force: bool, multiplier: float) -> None:
    if force or latest_shortlist_date() is None:
        r = run_eod_stage(multiplier=multiplier)
        print(f"[n500] EOD shortlist for {r['scan_date']}: {r['shortlist']} names "
              f"(universe {r['universe']}, skipped {r['skipped']})")


def _print_hits(res: dict) -> None:
    print(f"\n[n500] {res['scan_ts']}  final hits {res['final']} "
          f"of {res['shortlist']} shortlisted (yesterday = {res['scan_date']})")
    print(f"{'symbol':<13}{'spike':>7}{'turnover(Cr)':>13}{'prev_close':>11}"
          f"{'ltp':>10}{'% > close':>10}")
    for h in res["hits"]:
        pct = (h.ltp / h.close_yday - 1) * 100
        print(f"{h.symbol:<13}{h.spike_ratio:>6.2f}x{h.turnover_yday/1e7:>12.1f}"
              f"{h.close_yday:>11.2f}{h.ltp:>10.2f}{pct:>+9.1f}%")


def main() -> None:
    p = argparse.ArgumentParser(description="Nifty 500 momentum scanner.")
    p.add_argument("--watch", type=int, default=0, help="re-poll every N minutes")
    p.add_argument("--eod", action="store_true", help="force-rebuild EOD shortlist")
    p.add_argument("--multiplier", type=float, default=1.0)
    args = p.parse_args()

    _ensure_shortlist(args.eod, args.multiplier)
    _print_hits(run_live_stage())

    if args.watch:
        print(f"\n[n500] watching — re-scan every {args.watch} min (Ctrl-C to stop)")
        while True:
            time.sleep(args.watch * 60)
            try:
                _print_hits(run_live_stage())
            except Exception as exc:  # noqa: BLE001
                print(f"[n500] scan failed: {exc}")


if __name__ == "__main__":
    main()
