"""
data/fo/participant_oi.py — NSE daily participant-wise OI (FII/DII/Pro/Client).

SEGMENT-level positioning (NOT per stock): the daily NSCCL CSV gives, per client
category, long/short open interest (in NUMBER OF CONTRACTS) across index/stock
futures and options. We surface FII net-position direction + day change — the
most-watched sentiment gauge — as CONTEXT, never a prediction (FO_OI_MVP rule).

CSV shape (confirmed against a live file):
  line 0 : title
  line 1 : header (Client Type, Future Index Long, ... , Total Short Contracts)
  lines  : Client / DII / FII / Pro / TOTAL — 14 numeric columns each

Entry points:
    fetch_participant_oi(d, session=None) -> list[dict]     # parsed rows
    ingest_participant_day(d, conn, ...) -> int             # store to fo_participant
    participant_summary(conn=None, as_of=None) -> dict      # FII net + day change
    backfill(days=200, ...) -> dict                         # resumable, rate-limited

CLI:
    python -m data.fo.participant_oi                # latest day + summary
    python -m data.fo.participant_oi --backfill 200
"""

from __future__ import annotations

import argparse
import time
from datetime import date, timedelta

import requests

import bhavcopy
import db
from data.fo import store

_URL = "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv"
_CLIENT_TYPES = ("Client", "DII", "FII", "Pro", "TOTAL")


def _num(s: str):
    s = (s or "").strip().replace(",", "")
    if s == "" or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_participant_csv(text: str) -> list[dict]:
    """Pure parser: CSV text -> one dict per client type with the 14 OI columns.

    Robust to the title/header lines (dropped because their first field is not a
    known client type) and trailing whitespace in NSE's headers.
    """
    rows: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [p.strip().strip('"') for p in line.split(",")]
        ct = parts[0].strip()
        if ct not in _CLIENT_TYPES or len(parts) < 15:
            continue
        nums = [_num(p) for p in parts[1:15]]
        row = {"client_type": ct}
        row.update(dict(zip(store.PARTICIPANT_COLS, nums)))
        rows.append(row)
    return rows


def fetch_participant_oi(d: date, session: requests.Session | None = None) -> list[dict]:
    """Fetch + parse one day's participant-OI CSV. Raises HTTPError on holiday 404."""
    url = _URL.format(ddmmyyyy=d.strftime("%d%m%Y"))
    sess = session or bhavcopy._new_session()
    resp = sess.get(url, timeout=20)
    resp.raise_for_status()
    return parse_participant_csv(resp.text)


def ingest_participant_day(d: date, conn, *, session: requests.Session | None = None) -> int:
    rows = fetch_participant_oi(d, session)
    td = d.isoformat()
    records = [(td, r["client_type"]) + tuple(r[c] for c in store.PARTICIPANT_COLS)
               for r in rows]
    return store.save_participant(records, conn)


def participant_net(row: dict) -> dict:
    """Net positions (long − short), in contracts, from one participant row.

    index_fut_net is the headline FII sentiment gauge analysts quote; total_net
    spans futures + options long/short contracts.
    """
    def g(k):
        return row.get(k) or 0.0
    idx_fut = g("fut_idx_long") - g("fut_idx_short")
    stk_fut = g("fut_stk_long") - g("fut_stk_short")
    return {
        "index_fut_net": idx_fut,
        "stock_fut_net": stk_fut,
        "fut_net": idx_fut + stk_fut,
        "total_net": g("total_long") - g("total_short"),
    }


def _direction(net: float) -> str:
    return "net long" if net > 0 else "net short" if net < 0 else "flat"


def participant_summary(conn=None, *, as_of: str | None = None) -> dict:
    """FII (and all-category) net positioning for a date + change vs the prior day.

    Returns direction labels that are FACTUAL (the sign of the net position), not
    predictions.
    """
    with db._maybe_conn(conn) as c:
        dates = store.participant_dates(c)
        if not dates:
            return {}
        as_of = as_of or dates[-1]
        prev = None
        if as_of in dates:
            i = dates.index(as_of)
            prev = dates[i - 1] if i > 0 else None

        today = {r["client_type"]: r for r in store.get_participant(as_of, c)}
        yday = {r["client_type"]: r for r in store.get_participant(prev, c)} if prev else {}

        cats = {}
        for ct in _CLIENT_TYPES:
            if ct not in today:
                continue
            net = participant_net(today[ct])
            prev_net = participant_net(yday[ct]) if ct in yday else None
            cats[ct] = {
                **net,
                "index_fut_net_chg": (net["index_fut_net"] - prev_net["index_fut_net"])
                                     if prev_net else None,
                "fut_net_chg": (net["fut_net"] - prev_net["fut_net"]) if prev_net else None,
                "direction_index_fut": _direction(net["index_fut_net"]),
            }
    fii = cats.get("FII", {})
    return {"trade_date": as_of, "prev_date": prev, "by_client": cats, "fii": fii}


def backfill(*, days: int = 200, pause: float = 0.4, conn=None, verbose: bool = True) -> dict:
    """Ingest the last ``days`` calendar days of participant OI (resumable, rate-limited)."""
    owns = conn is None
    c = conn or db.connect()
    sess = bhavcopy._new_session()
    store.init_fo(c)

    end = bhavcopy.latest_trading_day()
    start = end - timedelta(days=days)
    done = skipped = holidays = failed = 0
    d = end
    try:
        while d >= start:
            if d.weekday() >= 5:
                d -= timedelta(days=1)
                continue
            td = d.isoformat()
            if store.has_participant_day(td, c):
                skipped += 1
                d -= timedelta(days=1)
                continue
            try:
                n = ingest_participant_day(d, c, session=sess)
                c.commit()
                done += 1
                if verbose:
                    print(f"[fo-participant] {td}  rows={n}")
            except requests.HTTPError:
                holidays += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"[fo-participant] {td}  ERROR {type(exc).__name__}: {exc}")
            time.sleep(pause)
            d -= timedelta(days=1)
    finally:
        if owns:
            c.close()
    summary = {"ingested": done, "already_had": skipped,
               "holidays_skipped": holidays, "failed": failed}
    if verbose:
        print(f"[fo-participant] backfill done: {summary}")
    return summary


def main() -> None:
    import sys
    try:  # Windows console is cp1252; keep the CLI crash-proof on non-ASCII
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    p = argparse.ArgumentParser(description="NSE participant-wise OI ingestion (Phase 3).")
    p.add_argument("--backfill", type=int, metavar="DAYS")
    p.add_argument("--pause", type=float, default=0.4)
    args = p.parse_args()

    conn = db.connect()
    store.init_fo(conn)
    try:
        if args.backfill:
            backfill(days=args.backfill, pause=args.pause, conn=conn)
        else:
            d = bhavcopy.latest_trading_day()
            for _ in range(6):
                try:
                    n = ingest_participant_day(d, conn)
                    conn.commit()
                    print(f"[fo-participant] ingested {d.isoformat()} rows={n}")
                    break
                except requests.HTTPError:
                    d -= timedelta(days=1)
                    while d.weekday() >= 5:
                        d -= timedelta(days=1)
            else:
                print("[fo-participant] no CSV in last 6 days")

        s = participant_summary(conn)
        if s:
            print(f"\nParticipant OI - {s['trade_date']} (chg vs {s['prev_date']}), contracts:")
            print(f"  {'client':<8}{'idx_fut_net':>13}{'chg_idx_fut':>13}{'stk_fut_net':>13}"
                  f"{'total_net':>13}  direction(idx fut)")
            for ct, v in s["by_client"].items():
                chg = f"{v['index_fut_net_chg']:+,.0f}" if v["index_fut_net_chg"] is not None else "n/a"
                print(f"  {ct:<8}{v['index_fut_net']:>13,.0f}{chg:>12}{v['stock_fut_net']:>13,.0f}"
                      f"{v['total_net']:>13,.0f}  {v['direction_index_fut']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
