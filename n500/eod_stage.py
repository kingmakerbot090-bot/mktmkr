"""
n500/eod_stage.py — EOD stage: build EodRows from bhavcopy, apply spike+value.

For each Nifty-500 constituent, assemble the last `window` sessions' volumes
(oldest first, yesterday last), yesterday's turnover and close, then run
eod_pass(). Passers are persisted to n500_shortlist.

CRITICAL: bhavcopy turnover is in LACS. We convert to Rs here (× 100,000)
BEFORE eod_pass compares against the Rs 20-crore floor. Get this wrong and the
value floor silently filters everything (lacs << Rs floor) or nothing.
"""

from __future__ import annotations

import math
from datetime import timedelta

import requests

from bhavcopy import _new_session, fetch_bhavcopy, latest_trading_day
from n500.store import init_n500, save_shortlist
from n500.universe import nifty500
from n500_scanner import EodRow, eod_pass

LACS_TO_RS = 100_000  # bhavcopy turnover_lacs -> Rs


def _num(x) -> float | None:
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _fetch_days(n_days: int) -> dict:
    """date -> {SYMBOL: (traded_qty, turnover_lacs, close)} for last n_days sessions."""
    sess = _new_session()
    out: dict = {}
    d = latest_trading_day()
    guard = 0
    while len(out) < n_days and guard < n_days * 3:
        guard += 1
        if d.weekday() < 5:
            try:
                bc = fetch_bhavcopy(d, session=sess)
                out[d] = {
                    str(r.symbol).upper(): (r.traded_qty, r.turnover_lacs, r.close)
                    for r in bc.itertuples()
                }
            except requests.HTTPError:
                pass  # holiday / not published
        d -= timedelta(days=1)
    return out


def build_eod_row(symbol, days, dates, yday, window) -> EodRow | None:
    """Pure: assemble one EodRow from fetched bhavcopy days. None if unusable.

    ``dates`` oldest->newest; ``yday`` is the latest session. Turnover is
    converted lacs -> Rs here.
    """
    su = symbol.upper()
    y = days.get(yday, {}).get(su)
    if y is None:
        return None  # suspended / missing yesterday
    vol_y, turn_lacs, close = _num(y[0]), _num(y[1]), _num(y[2])
    if vol_y is None or turn_lacs is None or close is None:
        return None
    vols = [_num(days[d][su][0]) for d in dates if su in days[d]]
    vols = [v for v in vols if v is not None]
    if len(vols) < window:
        return None  # < window sessions of history (recent listing etc.)
    return EodRow(
        symbol=symbol,
        volumes_5d=vols[-window:],              # oldest first, [-1] = yesterday
        turnover_yday=turn_lacs * LACS_TO_RS,   # LACS -> Rs
        close_yday=close,
    )


def run_eod_stage(*, multiplier: float = 1.0, window: int = 5, conn=None) -> dict:
    """Run the EOD stage across the Nifty 500; persist + return a summary."""
    symbols = nifty500()
    days = _fetch_days(window + 1)
    if not days:
        return {"scan_date": None, "universe": len(symbols), "shortlist": 0,
                "skipped": len(symbols), "hits": []}
    dates = sorted(days.keys())      # oldest -> newest
    yday = dates[-1]

    hits, skipped = [], 0
    for s in symbols:
        row = build_eod_row(s, days, dates, yday, window)
        if row is None:
            skipped += 1
            continue
        hit = eod_pass(row, multiplier=multiplier, window=window)
        if hit is not None:
            hits.append(hit)
    hits.sort(key=lambda h: h.spike_ratio, reverse=True)

    with _conn_ctx(conn) as c:
        init_n500(c)
        save_shortlist(str(yday), hits, c)

    return {"scan_date": str(yday), "universe": len(symbols),
            "shortlist": len(hits), "skipped": skipped, "hits": hits}


def _conn_ctx(conn):
    from db import _maybe_conn
    return _maybe_conn(conn)


if __name__ == "__main__":
    res = run_eod_stage()
    print(f"[n500 eod] scan_date={res['scan_date']} | universe={res['universe']} "
          f"| shortlist={res['shortlist']} | skipped={res['skipped']}")
    for h in res["hits"][:20]:
        print(f"  {h.symbol:<13} spike {h.spike_ratio:>5.2f}x  "
              f"turnover Rs {h.turnover_yday/1e7:>8.1f} Cr  close {h.close_yday}")
