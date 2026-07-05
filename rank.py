"""
rank.py — blend the EOD signals into a composite suspicion score and rank.

Reads stored candles (from bhavcopy + Kite historical) out of SQLite, computes
the three signals per symbol for a target date, blends them into a single
composite "worth watching" score, ranks the universe, and writes the top N to
the ``scores`` table as tomorrow's watchlist.

This is a screener: a high score means "unusual accumulation worth watching,"
never "manipulation" and never "buy" (see CLAUDE.md).

Public API:
    composite_score(signals_df, weights) -> pd.Series        # pure
    rank_universe(conn, target_date=None, ...) -> pd.DataFrame  # reads/writes DB
"""

from __future__ import annotations

import sqlite3

import pandas as pd

import db
import signals

# Heuristic blend weights — tuned later against SEBI-labeled cases (Phase 4).
# bidder_div is the core LIVE signal; among EOD signals, delivery + stealth-vol
# carry the accumulation story, with raw volume as supporting evidence.
DEFAULT_WEIGHTS: dict[str, float] = {
    "volume_z": 0.30,
    "delivery_jump": 0.40,
    "pv_divergence": 0.30,
}

DEFAULT_TOP_N = 30  # daily watchlist size (CLAUDE.md: stream only 20–50 names)


def composite_score(
    signals_df: pd.DataFrame, weights: dict[str, float] = DEFAULT_WEIGHTS
) -> pd.Series:
    """Weighted blend of signal columns into one score. Pure, no side effects.

    Missing/NaN signal values contribute 0 (a symbol with too little history to
    compute a signal simply doesn't get credit for it). Only columns present in
    ``signals_df`` are used.
    """
    score = pd.Series(0.0, index=signals_df.index)
    for col, weight in weights.items():
        if col in signals_df.columns:
            score = score + weight * signals_df[col].fillna(0.0)
    return score.rename("composite")


def _signals_at_date(
    cdf: pd.DataFrame, target_date: str, window: int, flat_band: float
) -> dict[str, float] | None:
    """Compute the three signals for one symbol and return the target-date row.

    Returns None if the symbol has no candle on ``target_date``.
    """
    mask = cdf["date"] == target_date
    if not mask.any():
        return None
    idx = cdf.index[mask][-1]  # last (should be unique) row for that date
    sig = signals.compute_all(cdf, window=window, flat_band=flat_band)
    row = sig.loc[idx]
    return {
        "volume_z": float(row["volume_z"]) if pd.notna(row["volume_z"]) else None,
        "delivery_jump": (
            float(row["delivery_jump"]) if pd.notna(row["delivery_jump"]) else None
        ),
        "pv_divergence": (
            float(row["pv_divergence"]) if pd.notna(row["pv_divergence"]) else None
        ),
    }


def rank_universe(
    conn: sqlite3.Connection,
    target_date: str | None = None,
    *,
    window: int = signals.DEFAULT_WINDOW,
    flat_band: float = signals.DEFAULT_FLAT_BAND,
    weights: dict[str, float] = DEFAULT_WEIGHTS,
    top_n: int = DEFAULT_TOP_N,
    write: bool = True,
) -> pd.DataFrame:
    """Rank the stored universe for ``target_date`` and write the top N.

    Args:
        conn: open SQLite connection (see db.connect).
        target_date: ISO 'YYYY-MM-DD'; defaults to the latest date in candles.
        window/flat_band: signal parameters (passed through to signals).
        weights: composite blend weights.
        top_n: how many names to persist as the watchlist.
        write: if True, upsert the top N into the ``scores`` table.

    Returns:
        The full ranked DataFrame (all symbols scored on ``target_date``),
        columns: symbol, date, volume_z, delivery_jump, pv_divergence,
        composite, rank — sorted by composite descending.
    """
    target_date = target_date or db.latest_candle_date(conn)
    if target_date is None:
        return pd.DataFrame(
            columns=["symbol", "date", "volume_z", "delivery_jump",
                     "pv_divergence", "composite", "rank"]
        )

    symbols = [
        r[0]
        for r in conn.execute("SELECT DISTINCT symbol FROM candles").fetchall()
    ]

    rows: list[dict] = []
    for sym in symbols:
        cdf = db.get_candles(sym, conn)
        if cdf.empty:
            continue
        sig = _signals_at_date(cdf, target_date, window, flat_band)
        if sig is None:
            continue
        rows.append({"symbol": sym, "date": target_date, **sig})

    if not rows:
        return pd.DataFrame(
            columns=["symbol", "date", "volume_z", "delivery_jump",
                     "pv_divergence", "composite", "rank"]
        )

    res = pd.DataFrame(rows)
    res["composite"] = composite_score(res, weights)
    res = res.sort_values("composite", ascending=False).reset_index(drop=True)
    res["rank"] = res.index + 1

    if write:
        for _, r in res.head(top_n).iterrows():
            db.upsert_score(r.to_dict(), conn)
        conn.commit()

    return res


def _demo() -> None:
    """Self-contained demo on synthetic data — runs without any Kite access."""
    from datetime import date, timedelta

    conn = db.connect(":memory:")
    db.init_db(conn)

    start = date(2026, 5, 1)
    dates = [start + timedelta(days=i) for i in range(40)]

    # (symbol, is_accumulation) — PUMP gets a stealthy vol+delivery ramp at the end
    plan = [("CALM", False), ("BORING", False), ("DRIFTER", False), ("PUMP", True)]
    for sym, accumulate in plan:
        recs = []
        for i, d in enumerate(dates):
            price = 100.0 + (0.1 * i if sym == "DRIFTER" else 0.0)  # mild drift
            vol = 100_000
            deliv = 35.0
            if accumulate and i >= 35:  # last 5 sessions: quiet accumulation
                vol = 500_000            # 5x volume
                deliv = 35.0 + (i - 34) * 6  # delivery % climbs 41 -> 65
                # price stays ~flat despite the volume — the tell
            recs.append({
                "symbol": sym, "date": d, "open": price, "high": price * 1.01,
                "low": price * 0.99, "close": price, "prev_close": price,
                "volume": vol, "deliverable_qty": int(vol * deliv / 100),
                "delivery_pct": deliv,
            })
        db.insert_candles(pd.DataFrame(recs), conn)

    res = rank_universe(conn, window=20, top_n=10)
    cols = ["rank", "symbol", "volume_z", "delivery_jump", "pv_divergence", "composite"]
    print("Ranked watchlist (synthetic):")
    print(res[cols].to_string(index=False))
    print("\nTop pick:", res.iloc[0]["symbol"],
          "(expected PUMP — stealth vol + rising delivery on a flat tape)")
    conn.close()


if __name__ == "__main__":
    _demo()
