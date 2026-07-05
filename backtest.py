"""
backtest.py — replay the EOD signals against known manipulation cases.

Goal (CLAUDE.md / Phase 4): take tickers from SEBI manipulation orders, replay
the EOD scanner over the months BEFORE the pump became obvious, and check
whether we'd have flagged "unusual accumulation worth watching" with useful lead
time — *before* the run-up, not after.

This validates the screener against labeled real cases. A flag here is still
only a flag: false positives (index inclusion, results, genuine buying) are
expected (CLAUDE.md). We measure hit rate and lead time, not "accuracy."

The replay is point-in-time safe by construction: the signals use trailing
windows (shift(1).rolling), so each day's score depends only on prior data — a
future spike never leaks backward into an earlier day's composite.

Data source: NSE bhavcopy gives daily OHLCV + delivery % for every EQ symbol,
so this whole phase runs WITHOUT a Kite token. One bhavcopy file per day covers
all tickers at once.

Public API:
    replay(cdf, ...) -> pd.DataFrame                 # per-day signals + composite
    evaluate_case(cdf, event_date, ...) -> dict      # flagged? lead? (pure)
    run_backtest(cases, conn, ...) -> pd.DataFrame    # reads stored candles
    populate_from_bhavcopy(tickers, frm, to, conn)    # NSE fetch, no Kite
    load_cases_csv(path) -> list[dict]
"""

from __future__ import annotations

import csv
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd

import db
import rank
import signals


def replay(
    cdf: pd.DataFrame,
    *,
    window: int = signals.DEFAULT_WINDOW,
    flat_band: float = signals.DEFAULT_FLAT_BAND,
    weights: dict[str, float] = rank.DEFAULT_WEIGHTS,
) -> pd.DataFrame:
    """Per-day signals + composite for one symbol's history (point-in-time).

    Returns a frame with: date, volume_z, delivery_jump, pv_divergence,
    composite — one row per candle, aligned to ``cdf`` order (assumed ascending
    by date).
    """
    sig = signals.compute_all(cdf, window=window, flat_band=flat_band)
    out = sig.reset_index(drop=True)
    if "date" in cdf.columns:
        out.insert(0, "date", cdf["date"].reset_index(drop=True))
    out["composite"] = rank.composite_score(sig, weights).reset_index(drop=True)
    return out


def evaluate_case(
    cdf: pd.DataFrame,
    event_date: str | date,
    *,
    threshold: float = 2.5,
    window: int = signals.DEFAULT_WINDOW,
    flat_band: float = signals.DEFAULT_FLAT_BAND,
    weights: dict[str, float] = rank.DEFAULT_WEIGHTS,
    lookback_days: int = 90,
    runup_horizon: int = 30,
) -> dict:
    """Did the scanner flag this name in the window BEFORE the event? (pure)

    Args:
        cdf: one symbol's candle history (needs 'date'; OHLCV + delivery_pct).
        event_date: the run-up / manipulation reference date from the SEBI order.
        threshold: composite level that counts as a flag. EOD composites are a
            blend of z-scores; ordinary noise peaks near ~1.5–2, so a flag cut
            of ~2.5+ is a sensible *starting* placeholder — this very harness is
            how you tune it against labeled cases.
        lookback_days: how many CALENDAR days before the event to look for a
            flag (default 90 ≈ one accumulation quarter). Flags older than this
            don't count as "predicting" this event.
        runup_horizon: calendar days after the event over which we measure the
            realized run-up, as a sanity check on the event date.

    Returns a dict describing whether/when we'd have flagged it and the lead.
    """
    cdf = cdf.sort_values("date").reset_index(drop=True)
    rep = replay(cdf, window=window, flat_band=flat_band, weights=weights)
    dates = pd.to_datetime(rep["date"])
    ev = pd.to_datetime(event_date)

    pre_mask = (dates < ev) & (dates >= ev - pd.Timedelta(days=lookback_days))
    pre = rep[pre_mask]
    flag_rows = pre[pre["composite"] >= threshold]
    flagged = not flag_rows.empty

    first_flag_date = None
    lead_trading_days = None
    if flagged:
        ff_idx = flag_rows.index[0]
        first_flag_date = str(rep.loc[ff_idx, "date"])
        # trading sessions from the first flag up to (not incl.) the event
        lead_trading_days = int(((dates >= dates.loc[ff_idx]) & (dates < ev)).sum())

    max_composite_pre = float(pre["composite"].max()) if not pre.empty else float("nan")

    # realized run-up after the event (sanity check the event date is real)
    runup_pct = None
    if "close" in cdf.columns:
        at_or_after = cdf.loc[dates.values >= ev, "close"]
        post = cdf.loc[(dates.values >= ev) & (dates.values <= (ev + pd.Timedelta(days=runup_horizon)).to_datetime64()), "close"]
        if not at_or_after.empty and not post.empty:
            base_close = float(at_or_after.iloc[0])
            if base_close:
                runup_pct = float(post.max() / base_close - 1.0)

    return {
        "event_date": str(pd.to_datetime(event_date).date()),
        "n_days": int(len(cdf)),
        "n_days_pre_window": int(len(pre)),
        "flagged_pre": flagged,
        "first_flag_date": first_flag_date,
        "lead_trading_days": lead_trading_days,
        "max_composite_pre": round(max_composite_pre, 3) if pd.notna(max_composite_pre) else None,
        "threshold": threshold,
        "runup_pct": round(runup_pct, 3) if runup_pct is not None else None,
    }


def run_backtest(
    cases: Iterable[Mapping[str, object]],
    conn: sqlite3.Connection,
    *,
    threshold: float = 2.5,
    window: int = signals.DEFAULT_WINDOW,
    flat_band: float = signals.DEFAULT_FLAT_BAND,
    weights: dict[str, float] = rank.DEFAULT_WEIGHTS,
    lookback_days: int = 90,
) -> pd.DataFrame:
    """Run evaluate_case for each {ticker, event_date} over stored candles.

    Candles must already be in the DB (see populate_from_bhavcopy). Missing
    tickers are reported with n_days=0 rather than skipped silently. Prints a
    summary (hit rate, median lead) and returns the per-case DataFrame.
    """
    rows: list[dict] = []
    for case in cases:
        ticker = str(case["ticker"]).strip().upper()
        event_date = case["event_date"]
        cdf = db.get_candles(ticker, conn)
        if cdf.empty:
            rows.append({
                "ticker": ticker, "event_date": str(event_date), "n_days": 0,
                "flagged_pre": None, "first_flag_date": None,
                "lead_trading_days": None, "max_composite_pre": None,
                "threshold": threshold, "runup_pct": None,
                "note": "no candles stored",
            })
            continue
        res = evaluate_case(
            cdf, event_date, threshold=threshold, window=window,
            flat_band=flat_band, weights=weights, lookback_days=lookback_days,
        )
        rows.append({"ticker": ticker, **res})

    out = pd.DataFrame(rows)
    _print_summary(out)
    return out


def _print_summary(out: pd.DataFrame) -> None:
    if out.empty or "n_days" not in out.columns:
        print("[backtest] no cases to summarize (cases.csv empty or unparsable).")
        return
    scored = out[out["n_days"] > 0]
    n = len(scored)
    if n == 0:
        print("[backtest] no cases had stored candles — populate first.")
        return
    hits = scored[scored["flagged_pre"] == True]  # noqa: E712
    leads = hits["lead_trading_days"].dropna()
    print(f"\n[backtest] {len(hits)}/{n} cases flagged pre-event "
          f"({len(hits) / n:.0%} hit rate)")
    if not leads.empty:
        print(f"[backtest] median lead: {int(leads.median())} trading days "
              f"(range {int(leads.min())}–{int(leads.max())})")


# ---------------------------------------------------------------------------
# Data loading: build the candles table from NSE bhavcopy (no Kite needed).
# ---------------------------------------------------------------------------

def populate_from_bhavcopy(
    tickers: Iterable[str],
    frm: str | date,
    to: str | date,
    conn: sqlite3.Connection,
    *,
    pause: float = 0.0,
    progress_every: int = 0,
) -> int:
    """Fetch daily bhavcopy across [frm, to], store candles for ``tickers``.

    One bhavcopy file per trading day covers every symbol, so this is N fetches
    for an N-day window regardless of how many tickers. Weekends are skipped;
    holidays (404) are skipped with a notice. Returns rows inserted.

    Args:
        pause: seconds to sleep between day-fetches — be polite to NSE on long
            (e.g. 1-year ≈ 250-request) pulls.
        progress_every: print a progress line every N trading days (0 = silent).

    Network-bound against NSE archives — no Kite token required.
    """
    import time

    import requests

    from bhavcopy import _new_session, fetch_bhavcopy

    wanted = {t.strip().upper() for t in tickers}
    d = _coerce_date(frm)
    end = _coerce_date(to)
    sess = _new_session()
    total = 0
    fetched = 0

    while d <= end:
        if d.weekday() < 5:  # skip Sat/Sun
            try:
                day = fetch_bhavcopy(d, session=sess)
            except requests.HTTPError:
                pass  # holiday/missing file — skip this day
            else:
                sub = day[day["symbol"].str.upper().isin(wanted)].copy()
                if not sub.empty:
                    # our schema uses 'volume'; bhavcopy calls it traded_qty
                    sub = sub.rename(columns={"traded_qty": "volume"})
                    total += db.insert_candles(sub, conn)
                fetched += 1
                if progress_every and fetched % progress_every == 0:
                    conn.commit()  # checkpoint long pulls
                    print(f"[backtest] {fetched} days fetched ({d}), "
                          f"{total} rows stored...", flush=True)
                if pause:
                    time.sleep(pause)
        d += timedelta(days=1)

    conn.commit()
    print(f"[backtest] stored {total} candle rows for {len(wanted)} tickers")
    return total


def _coerce_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return datetime.strptime(value, "%Y-%m-%d").date()


def load_cases_csv(path: str | Path) -> list[dict]:
    """Load backtest cases from a CSV with headers: ticker,event_date.

    event_date as 'YYYY-MM-DD'. Blank lines and '#'-comment rows are ignored.
    """
    cases: list[dict] = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("ticker") or row["ticker"].lstrip().startswith("#"):
                continue
            cases.append({
                "ticker": row["ticker"].strip(),
                "event_date": row["event_date"].strip(),
            })
    return cases


def _demo() -> None:
    """Synthetic offline demo: one planted manipulation case + one control."""
    conn = db.connect(":memory:")
    db.init_db(conn)

    start = date(2026, 1, 1)
    dates = [start + timedelta(days=i) for i in range(150)]
    event_idx = 120  # "run-up becomes obvious" here
    event_date = dates[event_idx].strftime("%Y-%m-%d")

    import math
    for sym, manipulated in [("FRAUDCO", True), ("CLEANCO", False)]:
        recs = []
        for i, dt in enumerate(dates):
            # baseline volume wobbles so the trailing z-score is well-defined
            vol = 100_000 + int(8_000 * math.sin(i / 3.0))
            deliv = 35.0 + 3.0 * math.sin(i / 5.0)
            price = 100.0
            if manipulated and 90 <= i < event_idx:
                # stealth accumulation: ~4x volume, rising delivery, flat price
                vol = 420_000 + int(20_000 * math.sin(i / 2.0))
                deliv = 45.0 + (i - 90) * 0.8
            if manipulated and i >= event_idx:
                price = 100.0 * (1.0 + 0.04 * (i - event_idx + 1))  # the run-up
            recs.append({
                "symbol": sym, "date": dt, "open": price, "high": price * 1.02,
                "low": price * 0.98, "close": price, "prev_close": price,
                "volume": vol, "deliverable_qty": int(vol * deliv / 100),
                "delivery_pct": round(deliv, 2),
            })
        db.insert_candles(pd.DataFrame(recs), conn)

    cases = [
        {"ticker": "FRAUDCO", "event_date": event_date},
        {"ticker": "CLEANCO", "event_date": event_date},
    ]
    print(f"Backtest demo (synthetic). Event date = {event_date}\n")
    # default threshold (2.5): FRAUDCO clears it by a mile, CLEANCO's z-noise
    # stays under it — the discrimination the harness is meant to validate.
    out = run_backtest(cases, conn)
    cols = ["ticker", "flagged_pre", "first_flag_date", "lead_trading_days",
            "max_composite_pre", "runup_pct"]
    print()
    print(out[cols].to_string(index=False))
    conn.close()


def main() -> None:
    """If cases.csv exists, backtest stored candles; else run the demo."""
    cases_path = Path(__file__).parent / "cases.csv"
    if cases_path.exists():
        cases = load_cases_csv(cases_path)
        conn = db.connect()
        db.init_db(conn)
        print(f"Loaded {len(cases)} cases from {cases_path.name}. "
              f"Backtesting against stored candles…")
        out = run_backtest(cases, conn)
        print()
        print(out.to_string(index=False))
        conn.close()
    else:
        _demo()


if __name__ == "__main__":
    main()
