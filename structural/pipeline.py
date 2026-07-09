"""
structural/pipeline.py — the operability FRONT GATE (STRUCTURAL_MVP Phase 4).

Nightly order becomes:
    structural (operability, from the store)
      -> operable pool (operability >= cutoff)
        -> EOD signals rank ONLY that pool
          -> gated watchlist (+ structural evidence attached per stock)

So the EOD scan no longer looks at the whole universe — only structurally
operable names proceed. Structural evidence is written to stock_state's
structural_json column (SEPARATE from EOD/live evidence), and the gated
watchlist is written to structural_watchlist.csv.

Operability is a WATCH-POOL filter, not a suspicion label; quarterly inputs are
stale-by-design (each carries its quarter tag). Cutoff/weights are UNTUNED.
"""

from __future__ import annotations

import time
from dataclasses import asdict

import db
import rank
from structural.operability import (OPERABILITY_CUTOFF, rank_operability,
                                    score_symbol)

WATCHLIST_CSV = db.DB_PATH.parent / "structural_watchlist.csv"


def run_front_gate(conn=None, *, cutoff: float = OPERABILITY_CUTOFF,
                   top_n: int = 50, attach_state: bool = True) -> dict:
    """Rank the operable pool by EOD composite; write the gated watchlist and
    attach structural evidence to stock_state. Returns a summary."""
    now = int(time.time())
    with db._maybe_conn(conn) as c:
        db.init_db(c)

        # 1) operability from the structural store -> operable pool
        op_scores = rank_operability(c)
        op_by_sym = {s.symbol: s for s in op_scores}
        operable = {s.symbol for s in op_scores if s.operability >= cutoff}

        # 2) EOD rank, restricted to the operable pool
        target = db.latest_candle_date(c)
        ranked = rank.rank_universe(c, target_date=target, write=False)
        if ranked.empty:
            return {"error": "no EOD candles ranked", "operable": len(operable)}
        gated = ranked[ranked["symbol"].isin(operable)].reset_index(drop=True)
        gated = gated.head(top_n)

        # 3) write gated watchlist (EOD composite + operability side by side)
        gated = gated.copy()
        gated["operability"] = gated["symbol"].map(
            lambda s: op_by_sym[s].operability if s in op_by_sym else None)
        gated["holder_explosion"] = gated["symbol"].map(
            lambda s: op_by_sym[s].holder_explosion if s in op_by_sym else None)
        gated.to_csv(WATCHLIST_CSV, index=False)

        # 4) structural evidence onto stock_state (SEPARATE column). Gate a name
        #    into the lifecycle as CANDIDATE if new, then attach structural_json.
        attached = 0
        if attach_state:
            for _, r in gated.iterrows():
                sym = r["symbol"]
                os_ = op_by_sym.get(sym)
                if os_ is None:
                    continue
                if db.get_state(sym, c) is None:
                    db.transition(sym, "CANDIDATE",
                                  f"structural gate: operable {os_.operability:.2f} "
                                  f"+ EOD composite {r['composite']:.2f}",
                                  confidence=round(os_.operability, 3), conn=c, now=now)
                db.upsert_state({"symbol": sym, "structural_json": asdict(os_),
                                 "last_update_ts": now}, c)
                attached += 1
        c.commit()

    summary = {
        "date": target, "universe_scored": len(ranked),
        "operable_pool": len(operable), "cutoff": cutoff,
        "gated_watchlist": len(gated), "structural_attached": attached,
    }
    return summary


def main() -> None:
    s = run_front_gate()
    print(f"FRONT GATE  {s.get('date')}")
    print(f"  EOD-universe scored : {s.get('universe_scored')}")
    print(f"  operable pool (>= {s['cutoff']}) : {s.get('operable_pool')}")
    print(f"  gated watchlist     : {s.get('gated_watchlist')}  "
          f"(structural evidence attached to {s.get('structural_attached')})")
    conn = db.connect()
    ranked = rank.rank_universe(conn, write=False)
    operable = {x.symbol for x in rank_operability(conn) if x.operability >= s["cutoff"]}
    gated = ranked[ranked["symbol"].isin(operable)].head(15)
    print(f"\n  {'symbol':<12}{'EOD comp':>9}{'operability':>12}{'hexpl':>8}")
    for _, r in gated.iterrows():
        o = score_symbol(r["symbol"], conn)
        print(f"  {r['symbol']:<12}{r['composite']:>9.2f}"
              f"{(o.operability if o else 0):>12.2f}{(o.holder_explosion if o else 0):>+8.2f}")


if __name__ == "__main__":
    main()
