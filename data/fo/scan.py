"""
data/fo/scan.py — the F&O positioning scanner (Phase 4).

Nightly, after the F&O bhavcopy lands: pull every Phase-2/3 signal per underlying,
rank, persist to fo_scan_results, and print the positioning report. Reads only
fo_* tables + the equity delivery store; writes only fo_scan_results (sibling
tool — never the manipulation brain).

Ranking (persistence × oi_percentile × delivery_confirmed) is a PLACEHOLDER
heuristic — UNTUNED until Phase 5 measures whether any of it carries an edge.

LANGUAGE: rows describe "positioning consistent with X", never a prediction.

Layout note: lives in the fo package as scan.py (like n500/scan.py), not the
brief's `pipeline/fo_scan.py` — keeps the tool self-contained, matches siblings.

CLI:  python -m data.fo.scan [--as-of YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
from datetime import datetime

import db
from data.fo import fo_signals, store

_DIRECTIONAL = ("LONG_BUILDUP", "SHORT_BUILDUP", "SHORT_COVERING", "LONG_UNWINDING")
_DELIVERY_BOOST = 2.0   # UNTUNED: weight given to cash-delivery corroboration


def rank_score(sig: dict) -> float:
    """persistence × oi_percentile × delivery_confirmed (UNTUNED placeholder).

    Non-directional regimes (NEUTRAL / EXPIRY_SKIP / None) score 0 — they are not
    positioning events to rank.
    """
    if sig["regime"] not in _DIRECTIONAL:
        return 0.0
    streak = sig.get("streak") or 0
    pct = sig["oi_pctile"] if sig.get("oi_pctile") is not None else 0.5
    boost = _DELIVERY_BOOST if sig.get("delivery_confirmed") else 1.0
    return streak * pct * boost


def run_scan(conn=None, *, as_of: str | None = None, cfg: dict | None = None) -> dict:
    """Compute + persist tonight's positioning scan. Returns a summary + rows."""
    with db._maybe_conn(conn) as c:
        sigs = fo_signals.scan_universe(c, as_of=as_of, cfg=cfg)
        if not sigs:
            return {"trade_date": None, "n": 0, "rows": []}
        as_of = sigs[0]["trade_date"]
        for s in sigs:
            osig = fo_signals.options_signal(s["underlying"], c, as_of=as_of, scope="near")
            s["pcr"] = osig["pcr"] if osig else None
            s["rank_score"] = rank_score(s)
        ranked = sorted(sigs, key=lambda s: s["rank_score"], reverse=True)
        for i, s in enumerate(ranked, 1):
            s["rank"] = i
        scan_ts = datetime.now().isoformat(timespec="seconds")
        store.save_scan_results(scan_ts, as_of, ranked, c)
        c.commit()   # run_scan persists regardless of who owns the connection

    n_expiry = sum(1 for s in ranked if s["regime"] == "EXPIRY_SKIP")
    return {"trade_date": as_of, "scan_ts": scan_ts, "n": len(ranked),
            "n_expiry_skip": n_expiry, "rows": ranked}


def _print_report(res: dict, top: int = 10) -> None:
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    rows = res["rows"]
    if not rows:
        print("no fo data — run the Phase-1 ingestion first")
        return
    print(f"F&O POSITIONING - {res['trade_date']}  ({res['n']} underlyings, "
          f"{res['n_expiry_skip']} in expiry window)")
    print("  positioning CONTEXT, not a prediction; ranking weights UNTUNED\n")

    def block(title, regimes):
        sub = [r for r in rows if r["regime"] in regimes]
        print(f"{title}  ({len(sub)})")
        print(f"  {'#':>2} {'underlying':<12}{'streak':>7}{'oi_pct':>8}{'PCR':>7}"
              f"{'deliv_z':>9}  confirmed")
        for r in sub[:top]:
            pct = f"{r['oi_pctile']:.0%}" if r["oi_pctile"] is not None else "  n/a"
            pcrv = f"{r['pcr']:.2f}" if r["pcr"] is not None else " n/a"
            dz = f"{r['delivery_jump_z']:+.2f}" if r["delivery_jump_z"] is not None else "  n/a"
            print(f"  {r['rank']:>2} {r['underlying']:<12}{r['streak']:>7}{pct:>8}{pcrv:>7}"
                  f"{dz:>9}  {r['delivery_confirmed'] or ''}")
        print()

    block("LONG BUILDUPS (OI up, price up)", ("LONG_BUILDUP",))
    block("SHORT BUILDUPS (OI up, price down)", ("SHORT_BUILDUP",))
    block("NOTABLE UNWINDS (covering / long unwinding)", ("SHORT_COVERING", "LONG_UNWINDING"))

    confirmed = [r for r in rows if r["delivery_confirmed"]]
    if confirmed:
        print(f"DELIVERY-CONFIRMED (cash corroborates OI) - {len(confirmed)}:")
        for r in confirmed:
            print(f"  {r['underlying']:<12} {r['regime']:<15} streak={r['streak']} "
                  f"deliv_z={r['delivery_jump_z']:+.2f}")


def main() -> None:
    p = argparse.ArgumentParser(description="F&O positioning scanner (Phase 4).")
    p.add_argument("--as-of", help="trade date YYYY-MM-DD (default: latest ingested)")
    p.add_argument("--top", type=int, default=10)
    args = p.parse_args()
    conn = db.connect()
    store.init_fo(conn)
    try:
        res = run_scan(conn, as_of=args.as_of)
    finally:
        conn.close()
    _print_report(res, top=args.top)


if __name__ == "__main__":
    main()
