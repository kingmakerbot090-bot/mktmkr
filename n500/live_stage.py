"""
n500/live_stage.py — live momentum stage: LTP vs yesterday's close.

Takes the day's EOD shortlist, batches kite.quote() for LTP (max 500 symbols /
call — the shortlist fits in one call), applies the momentum leg (LTP strictly
above yesterday's close), and persists the final hits to n500_hits so runs are
comparable across the day. Kite quote calls go through the shared RateLimiter.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from auth import get_kite
from db import _maybe_conn
from historical import RateLimiter  # shared 3 req/s limiter (project's rate_limit)
from n500.store import (get_shortlist, init_n500, latest_shortlist_date,
                        save_hits)
from n500_scanner import ScanHit, apply_momentum, final_hits

IST = ZoneInfo("Asia/Kolkata")
_LIMITER = RateLimiter(rate=3, per=1.0)


def _shortlist_hits(scan_date: str, conn) -> list[ScanHit]:
    """Rebuild ScanHit objects from the stored shortlist (vol_* not needed live)."""
    return [
        ScanHit(symbol=r["symbol"], vol_yday=None, vol_avg5=None,
                spike_ratio=r["spike_ratio"], turnover_yday=r["turnover"],
                close_yday=r["close_yday"], ltp=None, momentum=None)
        for r in get_shortlist(scan_date, conn)
    ]


def _fetch_ltps(kite, symbols: list[str]) -> dict:
    ltps: dict = {}
    for i in range(0, len(symbols), 500):
        _LIMITER.acquire()
        q = kite.quote([f"NSE:{s}" for s in symbols[i:i + 500]])
        for key, v in q.items():
            ltps[key.split(":", 1)[1].upper()] = v.get("last_price")
    return ltps


def run_live_stage(scan_date: str | None = None, conn=None) -> dict:
    """One live scan: momentum filter over the shortlist; persist final hits."""
    with _maybe_conn(conn) as c:
        init_n500(c)
        scan_date = scan_date or latest_shortlist_date(c)
        if scan_date is None:
            return {"scan_date": None, "shortlist": 0, "final": 0, "hits": []}
        hits = _shortlist_hits(scan_date, c)

    kite = get_kite()
    ltps = _fetch_ltps(kite, [h.symbol for h in hits])
    for h in hits:
        ltp = ltps.get(h.symbol.upper())
        if ltp is not None:
            apply_momentum(h, ltp)

    finals = final_hits([h for h in hits if h.ltp is not None])
    scan_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with _maybe_conn(conn) as c:
        save_hits(scan_ts, scan_date, finals, c)

    return {"scan_date": scan_date, "scan_ts": scan_ts,
            "shortlist": len(hits), "final": len(finals), "hits": finals}
