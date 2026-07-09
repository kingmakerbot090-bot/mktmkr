"""
structural/operability.py — the operability score (STRUCTURAL_MVP Phase 3).

Pure functions over the shareholding + corp_events tables → a per-stock
"operability" score that becomes the pipeline FRONT GATE (only operable names
proceed to the EOD scan). Operability = "structurally cheap to operate", which
describes thousands of legitimate promoter-led companies. It is a WATCH-POOL
filter, NEVER a suspicion label.

Legs (each 0..1, higher = structurally easier to operate):
    float_tightness      low free float
    promoter_conc        high promoter %, + a pledge kicker
    institution_absence  low FII+DII (no sophisticated counterweight)
    alloty_flag          a recent PREF_ALLOTMENT / WARRANTS event (RRP setup)

holder_explosion (q/q jump in public-shareholder count) is a DISTRIBUTION
signal — a dump may already be UNDERWAY, not upcoming — so it is carried as a
SEPARATE field and NEVER blended into the operability number.

All weights/cutoffs are PLACEHOLDER / UNTUNED. Quarterly inputs are STALE BY
DESIGN — every score carries its quarter tag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

import db

# --- UNTUNED placeholders (config) ---
OPERABILITY_WEIGHTS = {
    "float_tightness": 0.30,
    "promoter_conc": 0.30,
    "institution_absence": 0.30,
    "alloty_flag": 0.10,
}
OPERABILITY_CUTOFF = 0.55        # front-gate cutoff (Phase 4 consumes this)
ALLOTY_WINDOW_DAYS = 180         # "recent" preferential-allotment lookback


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


# ----------------------------- pure legs -----------------------------

def float_tightness(free_float_pct) -> float:
    """Low free float -> high. free_float 25% -> 1.0, 75% -> 0.0 (linear)."""
    if free_float_pct is None:
        return 0.0
    return _clamp((75.0 - float(free_float_pct)) / 50.0)


def promoter_conc(promoter_pct, pledge_pct=None) -> float:
    """High promoter concentration -> high; pledged promoter shares add a kicker.
    promoter 25% -> 0, 75% -> 1; pledge adds up to +0.30."""
    if promoter_pct is None:
        return 0.0
    base = _clamp((float(promoter_pct) - 25.0) / 50.0)
    kicker = _clamp((float(pledge_pct or 0.0)) / 50.0, 0.0, 0.30)
    return _clamp(base + kicker)


def institution_absence(fii_pct, dii_pct) -> float:
    """Low institutional holding -> high (no sophisticated counterweight).
    FII+DII 0% -> 1.0, 30%+ -> 0.0."""
    inst = float(fii_pct or 0.0) + float(dii_pct or 0.0)
    return _clamp((30.0 - inst) / 30.0)


def alloty_flag(events, as_of: str, window_days: int = ALLOTY_WINDOW_DAYS) -> float:
    """1.0 if a PREF_ALLOTMENT / WARRANTS event falls within window_days before
    ``as_of``, else 0.0. ``events`` are corp_events dicts (category, event_date)."""
    try:
        ref = datetime.strptime(as_of[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return 0.0
    for e in events or []:
        if e.get("category") not in ("PREF_ALLOTMENT", "WARRANTS"):
            continue
        try:
            d = datetime.strptime(str(e.get("event_date"))[:10], "%Y-%m-%d")
        except ValueError:
            continue
        if 0 <= (ref - d).days <= window_days:
            return 1.0
    return 0.0


def holder_explosion(history) -> float:
    """Latest q/q fractional change in public-shareholder count (SEPARATE signal).
    ``history`` = shareholding rows oldest-first. +0.20 = holders +20% q/q
    (distribution underway). 0.0 if not computable."""
    counts = [h.get("n_public_shareholders") for h in (history or [])
              if h.get("n_public_shareholders")]
    if len(counts) < 2 or not counts[-2]:
        return 0.0
    return round((counts[-1] - counts[-2]) / counts[-2], 4)


# ----------------------------- blend + orchestration -----------------------------

@dataclass
class OperabilityScore:
    symbol: str
    quarter: str | None
    operability: float                       # blend of the 4 precondition legs
    holder_explosion: float                  # SEPARATE distribution signal
    components: dict = field(default_factory=dict)


def operability(legs: dict, weights: dict = OPERABILITY_WEIGHTS) -> float:
    """Weighted blend of the four precondition legs. Pure. Never includes
    holder_explosion (a late-stage distribution signal)."""
    return round(sum(weights[k] * legs.get(k, 0.0) for k in weights), 4)


def score_symbol(symbol: str, conn=None, as_of: str | None = None) -> OperabilityScore | None:
    """Read the structural store for one symbol and compute its score."""
    with db._maybe_conn(conn) as c:
        hist = db.get_shareholding(symbol, c)      # oldest-first
        events = db.get_corp_events(symbol, c)
    if not hist:
        return None
    latest = hist[-1]
    as_of = as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    legs = {
        "float_tightness": float_tightness(latest.get("free_float_pct")),
        "promoter_conc": promoter_conc(latest.get("promoter_pct"),
                                       latest.get("promoter_pledge_pct")),
        "institution_absence": institution_absence(latest.get("fii_pct"),
                                                    latest.get("dii_pct")),
        "alloty_flag": alloty_flag(events, as_of),
    }
    return OperabilityScore(
        symbol=symbol, quarter=latest.get("quarter"),
        operability=operability(legs), holder_explosion=holder_explosion(hist),
        components={**legs,
                    "promoter_pct": latest.get("promoter_pct"),
                    "free_float_pct": latest.get("free_float_pct"),
                    "inst_pct": round((latest.get("fii_pct") or 0)
                                      + (latest.get("dii_pct") or 0), 2),
                    "public_pct": latest.get("public_pct"),
                    "n_holders": latest.get("n_public_shareholders")},
    )


def rank_operability(conn=None, symbols=None) -> list[OperabilityScore]:
    """Score every symbol with stored shareholding, highest operability first."""
    with db._maybe_conn(conn) as c:
        syms = symbols or db.shareholding_symbols(c)
        out = [s for s in (score_symbol(sym, c) for sym in syms) if s]
    out.sort(key=lambda s: s.operability, reverse=True)
    return out


def _fmt(s: OperabilityScore) -> str:
    cc = s.components
    return (f"{s.symbol:<12} op {s.operability:.2f}  [ft {cc['float_tightness']:.2f} "
            f"pc {cc['promoter_conc']:.2f} ia {cc['institution_absence']:.2f} "
            f"af {cc['alloty_flag']:.0f}]  prom {cc['promoter_pct']}% inst {cc['inst_pct']}% "
            f"holders {cc['n_holders']}  hexpl {s.holder_explosion:+.2f} ({s.quarter})")


def main() -> None:
    ranked = rank_operability()
    n = len(ranked)
    print(f"operability ranked {n} symbols (weights UNTUNED). "
          f"cutoff {OPERABILITY_CUTOFF} -> {sum(1 for s in ranked if s.operability>=OPERABILITY_CUTOFF)} operable\n")
    print("=== TOP 20 (most operable — tight float, promoter-heavy, no institutions) ===")
    for s in ranked[:20]:
        print("  " + _fmt(s))
    print("\n=== BOTTOM 20 (least operable — should be liquid, institution-heavy) ===")
    for s in ranked[-20:]:
        print("  " + _fmt(s))
    print("\n=== highest holder_explosion (SEPARATE distribution signal, not operability) ===")
    for s in sorted(ranked, key=lambda x: x.holder_explosion, reverse=True)[:8]:
        print("  " + _fmt(s))


if __name__ == "__main__":
    main()
