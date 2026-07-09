"""
data/fo/fo_signals.py — F&O positioning signals (Phase 2).

Pure functions over the rollover-robust daily aggregates in fo_underlying_daily
(produced by fo_aggregate). NOTHING here labels a regime from raw near-month OI —
every regime flows through fo_aggregate.day_delta's TOTAL-OI delta (CLAUDE.md /
FO_OI_MVP rule).

NOTE on layout: this lives in the fo package (not `signals/fo_signals.py` as the
brief sketched) because a top-level `signals/` package would shadow the existing
`signals.py` equity-signal module. Same behaviour, no collision.

Signals:
  regime_series   : per-day regime for one underlying (EXPIRY_SKIP where the
                    aggregator says so — near expiry / crossover)
  current_streak  : consecutive same-regime days; EXPIRY_SKIP is transparent
                    (excluded, never a break)
  oi_percentile   : today's total OI vs its trailing-window distribution
  delivery_fusion : regime × cash-market delivery_jump z (the differentiated
                    signal) — "delivery-confirmed long/short buildup"

Store wrappers (underlying_signal / scan_universe) read fo_underlying_daily and
the EXISTING equity candles store; the maths stays in the pure fns above.

LANGUAGE RULE: outputs describe "positioning consistent with X" — never predict.
Thresholds are PLACEHOLDER/UNTUNED until Phase 5 measures them.
"""

from __future__ import annotations

from datetime import date

import pandas as pd

import db
import signals as eq_signals
from data.fo import store
from fo_aggregate import UnderlyingDay, day_delta
from fo_aggregate import regime as fo_regime

# --- config placeholders (UNTUNED until Phase 5) ---
MIN_OI_PCT = 0.01            # regime: min |total-OI %| to not be NEUTRAL
MIN_PX_PCT = 0.0025          # regime: min |price %| to not be NEUTRAL
EXPIRY_BUFFER_DAYS = 3       # day_delta expiry-window proxy
OI_PCTILE_WINDOW = 60        # trailing days for the OI percentile
OI_PCTILE_MIN_OBS = 20       # need at least this much history for a percentile
DELIVERY_Z_THRESH = 1.0      # delivery_jump z above which cash "confirms"
PERSIST_MIN = 3              # streak length considered "persistent" (Phase 4 ranks on it)

_TRANSPARENT = {"EXPIRY_SKIP", None}   # excluded from streaks, never a break


def _to_underlying_day(row: dict) -> UnderlyingDay:
    """Rebuild an UnderlyingDay from a stored fo_underlying_daily row."""
    ne = row.get("near_expiry")
    return UnderlyingDay(
        underlying=row["underlying"],
        trade_date=date.fromisoformat(row["trade_date"]),
        total_oi=row["total_oi"],
        near_oi=row["near_oi"],
        next_oi=row["next_oi"],
        far_oi=row["far_oi"],
        near_expiry=date.fromisoformat(ne) if ne else None,
        n_contracts=row["n_contracts"],
        close_near=row["close_near"],
        volume_total=row["volume_total"],
    )


def regime_series(
    days: list[dict],
    *,
    min_oi_pct: float = MIN_OI_PCT,
    min_px_pct: float = MIN_PX_PCT,
    expiry_buffer_days: int = EXPIRY_BUFFER_DAYS,
) -> list[dict]:
    """Per-day regime for one underlying, chronological in == chronological out.

    ``days`` are fo_underlying_daily rows (dicts) oldest-first. The first day has
    no predecessor so its regime is None. Every other day's regime comes from
    fo_aggregate.day_delta (rollover-robust) + fo_aggregate.regime.
    """
    out: list[dict] = []
    prev: UnderlyingDay | None = None
    for row in days:
        ud = _to_underlying_day(row)
        if prev is None:
            out.append({"trade_date": row["trade_date"], "regime": None,
                        "d_total_pct": None, "price_chg_pct": None,
                        "expiry_window": None, "note": "first day (no prior)"})
        else:
            delta = day_delta(ud, prev, expiry_buffer_days=expiry_buffer_days)
            reg = fo_regime(delta, min_oi_pct=min_oi_pct, min_px_pct=min_px_pct)
            out.append({"trade_date": row["trade_date"], "regime": reg,
                        "d_total_pct": delta.d_total_pct,
                        "price_chg_pct": delta.price_chg_pct,
                        "expiry_window": delta.expiry_window, "note": delta.note})
        prev = ud
    return out


def current_streak(regimes: list) -> tuple[str | None, int]:
    """(regime, run-length) of the most recent regime, oldest-first input.

    EXPIRY_SKIP (and the leading None) are TRANSPARENT — dropped before counting,
    so an expiry gap in the middle of a run does not break it. A different real
    regime (including NEUTRAL) does break it.
    """
    seq = [r for r in regimes if r not in _TRANSPARENT]
    if not seq:
        return (None, 0)
    cur = seq[-1]
    n = 0
    for r in reversed(seq):
        if r == cur:
            n += 1
        else:
            break
    return (cur, n)


def oi_percentile(
    total_oi_series: list,
    *,
    window: int = OI_PCTILE_WINDOW,
    min_obs: int = OI_PCTILE_MIN_OBS,
) -> float | None:
    """Percentile rank (0..1) of the latest total OI within its trailing window.

    Includes today in the window; uses (below + 0.5·equal)/n so it's a proper
    mid-rank. Returns None if there isn't at least ``min_obs`` of history — a
    percentile off a handful of days would be noise.
    """
    vals = [v for v in total_oi_series if v is not None]
    if len(vals) < min_obs:
        return None
    today = vals[-1]
    win = vals[-window:]
    n = len(win)
    below = sum(1 for v in win if v < today)
    equal = sum(1 for v in win if v == today)
    return (below + 0.5 * equal) / n


def delivery_fusion(
    regime: str | None,
    delivery_jump_z: float | None,
    *,
    deliv_thresh: float = DELIVERY_Z_THRESH,
) -> str | None:
    """Fuse an OI regime with the cash-market delivery_jump z-score.

    A buildup where the cash market ALSO shows unusually high delivery (z above
    threshold — real demand taken to demat, not intraday churn) is the
    differentiated read. Mirror for short buildup. Returns a descriptive tag or
    None (no confirmation / not a buildup / no cash data).
    """
    if regime is None or delivery_jump_z is None:
        return None
    if delivery_jump_z <= deliv_thresh:
        return None
    if regime == "LONG_BUILDUP":
        return "delivery-confirmed long buildup"
    if regime == "SHORT_BUILDUP":
        return "delivery-confirmed short buildup"
    return None


# --- options-derived signals (Phase 3): PCR + max-OI strikes -------------

def put_call_ratio(option_rows: list[dict]) -> float | None:
    """PCR-OI = Σ put OI / Σ call OI over the given option rows. None if no calls."""
    ce = sum((r.get("oi") or 0.0) for r in option_rows if r.get("option_type") == "CE")
    pe = sum((r.get("oi") or 0.0) for r in option_rows if r.get("option_type") == "PE")
    return (pe / ce) if ce > 0 else None


def top_oi_strikes(option_rows: list[dict], *, top: int = 3) -> dict:
    """Top-N call and put strikes by OI — the market's priced levels
    (max call OI ≈ resistance, max put OI ≈ support)."""
    ce = sorted((r for r in option_rows if r.get("option_type") == "CE"),
                key=lambda r: r.get("oi") or 0.0, reverse=True)
    pe = sorted((r for r in option_rows if r.get("option_type") == "PE"),
                key=lambda r: r.get("oi") or 0.0, reverse=True)
    return {"calls": [(r["strike"], r.get("oi")) for r in ce[:top]],
            "puts": [(r["strike"], r.get("oi")) for r in pe[:top]]}


# --------------------------------------------------------------------------
# Store wrappers — read fo_underlying_daily + the existing equity candles store.
# Impure (IO); all arithmetic delegated to the pure fns above.
# --------------------------------------------------------------------------

def _delivery_jump_z(symbol: str, trade_date_iso: str, conn) -> float | None:
    """Equity delivery_jump z for ``symbol`` on ``trade_date`` (None if no cash
    candle for that name/date — many large-cap F&O names aren't in the mid/small
    candle store, and indices never are)."""
    df = db.get_candles(symbol, conn)
    if df.empty or "delivery_pct" not in df.columns:
        return None
    dj = eq_signals.delivery_jump(df)
    matches = df.index[df["date"] == trade_date_iso]
    if len(matches) == 0:
        return None
    v = dj.iloc[matches[-1]]
    return None if pd.isna(v) else float(v)


def underlying_signal(underlying: str, conn=None, *, cfg: dict | None = None) -> dict | None:
    """Full Phase-2 signal row for one underlying on its latest stored day."""
    cfg = cfg or {}
    with db._maybe_conn(conn) as c:
        days = store.get_underlying_series(underlying, c)
        if not days:
            return None
        regs = regime_series(
            days,
            min_oi_pct=cfg.get("min_oi_pct", MIN_OI_PCT),
            min_px_pct=cfg.get("min_px_pct", MIN_PX_PCT),
            expiry_buffer_days=cfg.get("expiry_buffer_days", EXPIRY_BUFFER_DAYS),
        )
        latest = regs[-1]
        streak_reg, streak = current_streak([r["regime"] for r in regs])
        pctile = oi_percentile(
            [d["total_oi"] for d in days],
            window=cfg.get("oi_window", OI_PCTILE_WINDOW),
            min_obs=cfg.get("oi_min_obs", OI_PCTILE_MIN_OBS),
        )
        dj_z = _delivery_jump_z(underlying, latest["trade_date"], c)
        fusion = delivery_fusion(latest["regime"], dj_z,
                                 deliv_thresh=cfg.get("deliv_thresh", DELIVERY_Z_THRESH))
    return {
        "underlying": underlying,
        "trade_date": latest["trade_date"],
        "regime": latest["regime"],
        "streak_regime": streak_reg,
        "streak": streak,
        "persistent": streak >= PERSIST_MIN and streak_reg not in _TRANSPARENT,
        "oi_pctile": pctile,
        "delivery_jump_z": dj_z,
        "delivery_confirmed": fusion,
        "expiry_window": latest["expiry_window"],
        "note": latest["note"],
        "n_days": len(days),
    }


def _latest_option_date(underlying: str, c) -> str | None:
    row = c.execute("SELECT MAX(trade_date) d FROM fo_options WHERE underlying = ?",
                    (underlying,)).fetchone()
    return row["d"] if row and row["d"] else None


def options_signal(underlying: str, conn=None, *, as_of: str | None = None,
                   scope: str = "near", top: int = 3) -> dict | None:
    """PCR + max-OI strikes for one underlying. scope='near' uses the nearest
    expiry (the tradeable book); scope='all' aggregates every live expiry."""
    with db._maybe_conn(conn) as c:
        as_of = as_of or _latest_option_date(underlying, c)
        if not as_of:
            return None
        expiry = None
        if scope == "near":
            exps = store.option_expiries(underlying, as_of, c)
            if not exps:
                return None
            expiry = exps[0]
        rows = store.get_options(underlying, as_of, expiry=expiry, conn=c)
        if not rows:
            return None
        strikes = top_oi_strikes(rows, top=top)
    return {"underlying": underlying, "trade_date": as_of, "expiry": expiry,
            "scope": scope, "pcr": put_call_ratio(rows),
            "max_call_strikes": strikes["calls"], "max_put_strikes": strikes["puts"]}


def pcr(underlying: str, conn=None, *, as_of: str | None = None, scope: str = "near") -> float | None:
    """Put-call OI ratio for an underlying (nearest expiry by default)."""
    sig = options_signal(underlying, conn, as_of=as_of, scope=scope)
    return sig["pcr"] if sig else None


def max_oi_strikes(underlying: str, conn=None, *, as_of: str | None = None,
                   scope: str = "near", top: int = 3) -> dict | None:
    sig = options_signal(underlying, conn, as_of=as_of, scope=scope, top=top)
    if not sig:
        return None
    return {"calls": sig["max_call_strikes"], "puts": sig["max_put_strikes"],
            "expiry": sig["expiry"]}


def options_scan(conn=None, *, as_of: str | None = None, scope: str = "near") -> list[dict]:
    """Per-underlying PCR/strike table for every underlying with options on the date."""
    with db._maybe_conn(conn) as c:
        if as_of is None:
            row = c.execute("SELECT MAX(trade_date) d FROM fo_options").fetchone()
            as_of = row["d"] if row else None
        if not as_of:
            return []
        uls = [r[0] for r in c.execute(
            "SELECT DISTINCT underlying FROM fo_options WHERE trade_date = ? ORDER BY underlying",
            (as_of,)).fetchall()]
        out = []
        for ul in uls:
            sig = options_signal(ul, c, as_of=as_of, scope=scope)
            if sig is not None:
                out.append(sig)
        return out


def scan_universe(conn=None, *, as_of: str | None = None, cfg: dict | None = None) -> list[dict]:
    """Phase-2 nightly table: one signal row per F&O underlying present on the
    latest (or ``as_of``) trade date. Returns rows; persistence is Phase 4's job."""
    with db._maybe_conn(conn) as c:
        if as_of is None:
            row = c.execute("SELECT MAX(trade_date) d FROM fo_underlying_daily").fetchone()
            as_of = row["d"] if row else None
        if not as_of:
            return []
        uls = [r[0] for r in c.execute(
            "SELECT DISTINCT underlying FROM fo_underlying_daily WHERE trade_date = ? "
            "ORDER BY underlying", (as_of,)).fetchall()]
        out = []
        for ul in uls:
            sig = underlying_signal(ul, c, cfg=cfg)
            if sig is not None:
                out.append(sig)
        return out


def _fmt_pct(v) -> str:
    return f"{v:.0%}" if isinstance(v, (int, float)) else "  n/a"


def main() -> None:
    import argparse
    p = argparse.ArgumentParser(description="F&O positioning signals (Phase 2 nightly table).")
    p.add_argument("--as-of", help="trade date YYYY-MM-DD (default: latest ingested)")
    p.add_argument("--top", type=int, default=20, help="rows to print per regime group")
    args = p.parse_args()

    conn = db.connect()
    try:
        rows = scan_universe(conn, as_of=args.as_of)
    finally:
        conn.close()
    if not rows:
        print("no fo_underlying_daily data — run the Phase-1 ingestion first")
        return

    as_of = rows[0]["trade_date"]
    from collections import Counter
    counts = Counter(r["regime"] for r in rows)
    print(f"F&O positioning — {as_of}  ({len(rows)} underlyings)")
    print("regime distribution:", dict(counts))

    def show(title, reg):
        sub = [r for r in rows if r["regime"] == reg]
        sub.sort(key=lambda r: (r["persistent"], r["streak"], r["oi_pctile"] or 0), reverse=True)
        print(f"\n{title}  ({len(sub)})")
        print(f"  {'underlying':<13}{'streak':>7}{'oi_pctile':>11}{'deliv_z':>9}  confirmed")
        for r in sub[:args.top]:
            dz = f"{r['delivery_jump_z']:+.2f}" if r["delivery_jump_z"] is not None else "  n/a"
            print(f"  {r['underlying']:<13}{r['streak']:>7}{_fmt_pct(r['oi_pctile']):>11}"
                  f"{dz:>9}  {r['delivery_confirmed'] or ''}")

    show("LONG BUILDUP", "LONG_BUILDUP")
    show("SHORT BUILDUP", "SHORT_BUILDUP")
    confirmed = [r for r in rows if r["delivery_confirmed"]]
    print(f"\nDELIVERY-CONFIRMED (cash corroborates OI) — {len(confirmed)}:")
    for r in confirmed:
        print(f"  {r['underlying']:<13} {r['regime']:<15} streak={r['streak']} "
              f"deliv_z={r['delivery_jump_z']:+.2f}  {r['delivery_confirmed']}")


if __name__ == "__main__":
    main()
