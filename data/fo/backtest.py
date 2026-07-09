"""
data/fo/backtest.py — F&O positioning backtest (FO_OI_MVP Phase 5).

Question (honest): do the OI regimes carry any forward edge, and — since raw
regimes are universally watched — do PERSISTENCE and DELIVERY-FUSION add anything
over raw regime and over baseline? If they don't, the tracker is still useful as
positioning CONTEXT, but nothing in the UI may imply predictive power we didn't
measure.

Method (point-in-time safe, same discipline as the equity backtest):
  - The regime on day D uses only data through D (fo_aggregate.day_delta is
    trailing). The forward return is the LABEL, never an input.
  - Forward returns use the CASH equity close (continuous; avoids the near-month
    futures splice at expiry crossovers). Population = stock F&O underlyings that
    have cash candles; indices are excluded (no cash delivery/close anyway).
  - Variants per regime: raw / persistent (streak >= PERSIST_MIN) / delivery-
    confirmed (delivery_jump z > threshold that day). Buckets vs a baseline of
    every observed (underlying, day).

Directional scoring: bullish regimes (LONG_BUILDUP, SHORT_COVERING) score +fwd;
bearish (SHORT_BUILDUP, LONG_UNWINDING) score -fwd. hit = signed return > 0.

Run:  python -m data.fo.backtest [--horizons 1,3,5]
"""

from __future__ import annotations

import argparse

import db
import signals as eq_signals
from data.fo import fo_signals, store

HORIZONS = (1, 3, 5)
BULLISH = {"LONG_BUILDUP", "SHORT_COVERING"}
BEARISH = {"SHORT_BUILDUP", "LONG_UNWINDING"}
_DIRECTIONAL = BULLISH | BEARISH
_TRANSPARENT = {"EXPIRY_SKIP", None}


def streak_series(regimes: list) -> list[int]:
    """Streak length ENDING at each day (EXPIRY_SKIP/None transparent — carried,
    not counted, never a break). Same semantics as fo_signals.current_streak but
    for every prefix, so it's point-in-time per day."""
    out, run_reg, run = [], object(), 0
    for r in regimes:
        if r in _TRANSPARENT:
            out.append(run)               # skip carries the current run forward
            continue
        if r == run_reg:
            run += 1
        else:
            run_reg, run = r, 1
        out.append(run)
    return out


def forward_return(closes: list[float], i: int, n: int):
    """close[i+n]/close[i] - 1, or None if out of range / bad price."""
    if i + n >= len(closes):
        return None
    a, b = closes[i], closes[i + n]
    if not a or not b:
        return None
    return b / a - 1.0


def _signed(regime: str, ret: float) -> float:
    return ret if regime in BULLISH else -ret


def collect_observations(conn=None, *, horizons=HORIZONS,
                         deliv_thresh: float = fo_signals.DELIVERY_Z_THRESH) -> list[dict]:
    """One record per (underlying, day-with-a-directional-regime) + baseline rows.

    Returns a flat list; each record carries regime, streak, delivery-confirmed,
    and forward returns per horizon. Baseline records (regime='*') cover every
    day with a forward return, for the unconditional benchmark.
    """
    obs: list[dict] = []
    with db._maybe_conn(conn) as c:
        underlyings = [r[0] for r in c.execute(
            "SELECT DISTINCT underlying FROM fo_underlying_daily ORDER BY underlying").fetchall()]
        for ul in underlyings:
            fo_days = store.get_underlying_series(ul, c)
            if len(fo_days) < max(horizons) + 2:
                continue
            cash = db.get_candles(ul, c)
            if cash.empty or "close" not in cash.columns:
                continue  # index / no cash listing -> skip (correct)

            # cash close sequence + date->position (forward returns walk trading days)
            cash = cash.dropna(subset=["close"]).reset_index(drop=True)
            closes = cash["close"].tolist()
            pos = {d: i for i, d in enumerate(cash["date"].tolist())}
            dz = eq_signals.delivery_jump(cash)
            dz_by_date = {cash["date"].iloc[i]: (None if dz.iloc[i] != dz.iloc[i] else float(dz.iloc[i]))
                          for i in range(len(cash))}

            regs = fo_signals.regime_series(fo_days)
            streaks = streak_series([r["regime"] for r in regs])
            for k, rr in enumerate(regs):
                d = rr["trade_date"]
                if d not in pos:
                    continue
                i = pos[d]
                fwd = {n: forward_return(closes, i, n) for n in horizons}
                if all(v is None for v in fwd.values()):
                    continue
                # baseline: every day with a forward return
                obs.append({"underlying": ul, "date": d, "regime": "*",
                            "streak": 0, "confirmed": False, "fwd": fwd})
                reg = rr["regime"]
                if reg in _DIRECTIONAL:
                    confirmed = fo_signals.delivery_fusion(
                        reg, dz_by_date.get(d), deliv_thresh=deliv_thresh) is not None
                    obs.append({"underlying": ul, "date": d, "regime": reg,
                                "streak": streaks[k], "confirmed": confirmed, "fwd": fwd})
    return obs


def _bucket_stats(records: list[dict], regime: str, horizons) -> dict:
    stats = {"n": len(records)}
    for n in horizons:
        vals = [r["fwd"][n] for r in records if r["fwd"].get(n) is not None]
        if not vals:
            stats[n] = None
            continue
        mean = sum(vals) / len(vals)
        if regime == "*":
            hit = sum(1 for v in vals if v > 0) / len(vals)   # base up-rate
            signed = mean
        else:
            signed_vals = [_signed(regime, v) for v in vals]
            hit = sum(1 for v in signed_vals if v > 0) / len(vals)
            signed = sum(signed_vals) / len(signed_vals)
        stats[n] = {"n": len(vals), "mean": mean, "hit": hit, "signed": signed}
    return stats


def aggregate(obs: list[dict], *, horizons=HORIZONS, persist_min=fo_signals.PERSIST_MIN) -> dict:
    base = [o for o in obs if o["regime"] == "*"]
    out = {"baseline": _bucket_stats(base, "*", horizons), "variants": []}

    def add(label, regime, recs):
        out["variants"].append({"label": label, "regime": regime,
                                 "stats": _bucket_stats(recs, regime, horizons)})

    sig = [o for o in obs if o["regime"] != "*"]
    for reg in ("LONG_BUILDUP", "SHORT_BUILDUP", "SHORT_COVERING", "LONG_UNWINDING"):
        add("raw", reg, [o for o in sig if o["regime"] == reg])
    for reg in ("LONG_BUILDUP", "SHORT_BUILDUP"):
        add(f"persistent(>={persist_min})", reg,
            [o for o in sig if o["regime"] == reg and o["streak"] >= persist_min])
        add("delivery-confirmed", reg,
            [o for o in sig if o["regime"] == reg and o["confirmed"]])
    return out


def _fmt_cell(cell) -> str:
    if cell is None:
        return f"{'—':>22}"
    return f"{cell['mean']*100:>+7.2f}% {cell['hit']*100:>4.0f}% {cell['signed']*100:>+6.2f}% "


def print_report(agg: dict, horizons=HORIZONS) -> None:
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    b = agg["baseline"]
    print("=" * 96)
    print("F&O POSITIONING BACKTEST  —  forward CASH returns (mean% · hit% · signed-edge%), point-in-time")
    print("  hit% = directionally correct (bullish→up, bearish→down); baseline hit% = up-day rate")
    print("=" * 96)
    hdr = f"{'variant':<22}{'regime':<16}{'n':>7} " + " ".join(f"{'+'+str(n)+'d':^22}" for n in horizons)
    print(hdr)
    print("-" * 96)
    base_row = f"{'baseline':<22}{'(all days)':<16}{b['n']:>7} " + " ".join(_fmt_cell(b[n]) for n in horizons)
    print(base_row)
    print("-" * 96)
    last_reg = None
    for v in agg["variants"]:
        st = v["stats"]
        if v["regime"] != last_reg:
            print()
            last_reg = v["regime"]
        row = f"{v['label']:<22}{v['regime']:<16}{st['n']:>7} " + " ".join(_fmt_cell(st[n]) for n in horizons)
        print(row)
    print("-" * 96)
    print("Read: a bullish/bearish bucket earns its keep only if signed-edge% exceeds the baseline's")
    print("drift AND persistence/delivery-confirmed beat the raw-regime row. Thresholds UNTUNED.")


def main() -> None:
    p = argparse.ArgumentParser(description="F&O positioning backtest (Phase 5).")
    p.add_argument("--horizons", default="1,3,5")
    p.add_argument("--deliv-thresh", type=float, default=fo_signals.DELIVERY_Z_THRESH)
    args = p.parse_args()
    horizons = tuple(int(x) for x in args.horizons.split(","))
    conn = db.connect()
    try:
        obs = collect_observations(conn, horizons=horizons, deliv_thresh=args.deliv_thresh)
    finally:
        conn.close()
    agg = aggregate(obs, horizons=horizons)
    print_report(agg, horizons=horizons)


if __name__ == "__main__":
    main()
