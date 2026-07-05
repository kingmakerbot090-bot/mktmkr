"""
brain/promote.py — nightly EOD promotion engine (BRAIN_MVP Phase 2).

Runs after bhavcopy publishes and the EOD scan writes the `scores` table:
  - stocks whose EOD composite crosses the discovery threshold enter the
    lifecycle as CANDIDATE (confidence SEEDED from the EOD score);
  - already-gated stocks are re-affirmed (persistence ++ , evidence refreshed);
  - in-lifecycle stocks whose EOD signature has GONE start to decay (-> COOLING);
  - the gated pool is ranked by EOD score AND persistence (a stock accumulating
    for days outranks a one-day spike), and the top-N become WATCHING — that is
    tomorrow's live watchlist.

EOD GATES, live confirms: nothing here is promoted by live/chatter signals; this
engine only reads EOD scores. The scoring/ranking/decay math is pure and
unit-tested; DB writes (transitions, upserts) are at the edges.

The richer decay curve + scheduler are Phase 4; the decay here is a minimal
single-step so signatures that vanish don't linger forever.
"""

from __future__ import annotations

import csv
import time

import db

# --- UNTUNED placeholders (calibrate against SEBI-labeled cases) ---
DISCOVERY_THRESHOLD = 2.0    # EOD composite required to enter the lifecycle
SEED_SCALE = 5.0             # EOD score mapping to confidence ~1.0
PERSISTENCE_BONUS = 0.15     # per-day-in-state boost to the promotion rank
PERSISTENCE_CAP = 10         # cap days counted in the bonus
DECAY_STEP = 0.25            # confidence lost per scan when the signature is gone
CONFIDENCE_FLOOR = 0.10      # below this -> COOLING
DEFAULT_TOP_N = 50           # live watchlist size

_LIFECYCLE = ("CANDIDATE", "WATCHING", "FLAGGED")


# ----------------------------- pure math -----------------------------

def seed_confidence(eod_score: float, threshold: float = DISCOVERY_THRESHOLD,
                    scale: float = SEED_SCALE) -> float:
    """Initial confidence from an EOD score. 0 below threshold, capped at 1."""
    if eod_score < threshold:
        return 0.0
    return max(0.0, min(1.0, eod_score / scale))


def rank_score(eod_score: float, days_in_state: int,
               bonus: float = PERSISTENCE_BONUS, cap: int = PERSISTENCE_CAP) -> float:
    """State-aware promotion rank: EOD score boosted by persistence.

    A stock that's been accumulating for days outranks a higher one-day spike.
    """
    days = min(max(int(days_in_state or 0), 0), cap)
    return float(eod_score or 0.0) * (1.0 + bonus * days)


def decay_step(confidence: float, step: float = DECAY_STEP) -> float:
    """One decay decrement (Phase 4 replaces this with a proper curve)."""
    return max(0.0, float(confidence or 0.0) - step)


def should_cool(confidence: float, floor: float = CONFIDENCE_FLOOR) -> bool:
    return float(confidence or 0.0) < floor


# ----------------------------- orchestration -----------------------------

def _latest_score_date(conn) -> str | None:
    row = conn.execute("SELECT MAX(date) AS d FROM scores").fetchone()
    return row["d"] if row and row["d"] else None


def _eod_rows(conn, target_date):
    """symbol -> (score, signature_dict) for a scores date."""
    out = {}
    df = db.get_watchlist(target_date, conn)
    for _, r in df.iterrows():
        score = float(r["composite"]) if r["composite"] is not None else 0.0
        out[r["symbol"]] = (score, {
            "volume_z": r.get("volume_z"), "delivery_jump": r.get("delivery_jump"),
            "pv_divergence": r.get("pv_divergence"), "composite": score,
        })
    return out


def run_promotion(
    conn,
    *,
    target_date: str | None = None,
    discovery_threshold: float = DISCOVERY_THRESHOLD,
    top_n: int = DEFAULT_TOP_N,
    now: int | None = None,
    write_csv: bool = False,
) -> dict:
    """Run one nightly promotion pass against the scores table. Returns a summary."""
    now = int(time.time()) if now is None else int(now)
    target_date = target_date or _latest_score_date(conn)
    summary = {"date": target_date, "candidates_new": 0, "reaffirmed": 0,
               "decayed": 0, "cooled": 0, "promoted_watching": 0, "watchlist": 0}
    if target_date is None:
        return summary

    gated = {s: v for s, v in _eod_rows(conn, target_date).items()
             if v[0] >= discovery_threshold}

    # 1) gated stocks: enter as CANDIDATE (new / re-entry) or re-affirm
    for sym, (score, sig) in gated.items():
        st = db.get_state(sym, conn)
        if st is None or st["state"] in ("COOLING", "EXPIRED"):
            db.transition(sym, "CANDIDATE",
                          f"EOD composite {score:.2f} >= discovery {discovery_threshold}",
                          confidence=seed_confidence(score, discovery_threshold),
                          conn=conn, now=now)
            db.upsert_state({"symbol": sym, "eod_score": score,
                             "eod_signature_json": sig, "last_update_ts": now}, conn)
            summary["candidates_new"] += 1
        else:
            conf = max(st["confidence"] or 0.0, seed_confidence(score, discovery_threshold))
            db.upsert_state({"symbol": sym, "eod_score": score,
                             "eod_signature_json": sig, "confidence": conf,
                             "days_in_state": (st["days_in_state"] or 0) + 1,
                             "decay_clock": 0, "last_update_ts": now}, conn)
            summary["reaffirmed"] += 1

    # 2) in-lifecycle but EOD signature gone -> decay (-> COOLING under floor)
    for state in _LIFECYCLE:
        for st in db.all_in_state(state, conn):
            sym = st["symbol"]
            if sym in gated:
                continue
            new_conf = decay_step(st["confidence"] or 0.0)
            if should_cool(new_conf):
                db.transition(sym, "COOLING",
                              f"EOD signature gone; confidence {new_conf:.2f} < floor",
                              confidence=new_conf, conn=conn, now=now)
                summary["cooled"] += 1
            else:
                db.upsert_state({"symbol": sym, "confidence": new_conf,
                                 "decay_clock": (st["decay_clock"] or 0) + 1,
                                 "last_update_ts": now}, conn)
                summary["decayed"] += 1

    # 3) rank the gated lifecycle pool, promote top-N CANDIDATEs to WATCHING
    pool = []
    for state in _LIFECYCLE:
        for st in db.all_in_state(state, conn):
            if st["symbol"] in gated:
                pool.append(st)
    pool.sort(key=lambda s: rank_score(s["eod_score"], s["days_in_state"]), reverse=True)
    for st in pool[:top_n]:
        if st["state"] == "CANDIDATE":
            db.transition(st["symbol"], "WATCHING",
                          f"top-{top_n} promote (rank {rank_score(st['eod_score'], st['days_in_state']):.2f})",
                          confidence=st["confidence"], conn=conn, now=now)
            summary["promoted_watching"] += 1

    conn.commit()
    summary["watchlist"] = len(get_brain_watchlist(conn))
    if write_csv:
        _write_watchlist_csv(conn)
    return summary


def get_brain_watchlist(conn) -> list[dict]:
    """Current live watchlist: WATCHING + FLAGGED, by rank score desc."""
    rows = db.all_in_state("WATCHING", conn) + db.all_in_state("FLAGGED", conn)
    rows.sort(key=lambda s: rank_score(s["eod_score"], s["days_in_state"]), reverse=True)
    return rows


def _write_watchlist_csv(conn) -> None:
    """Write the brain watchlist to brain_watchlist.csv (NOT the scan's
    watchlist.csv, which the dashboard/scan own)."""
    path = db.DB_PATH.parent / "brain_watchlist.csv"
    rows = get_brain_watchlist(conn)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "state", "confidence", "eod_score", "days_in_state", "rank_score"])
        for s in rows:
            w.writerow([s["symbol"], s["state"], round(s["confidence"] or 0, 3),
                        round(s["eod_score"] or 0, 3), s["days_in_state"] or 0,
                        round(rank_score(s["eod_score"], s["days_in_state"]), 3)])


def main() -> None:
    conn = db.connect()
    db.init_db(conn)
    summary = run_promotion(conn, write_csv=True)
    print("Promotion run:", summary)
    print("\nLive watchlist (WATCHING/FLAGGED):")
    for s in get_brain_watchlist(conn)[:25]:
        print(f"  {s['symbol']:<12} {s['state']:<9} conf={s['confidence']:.2f} "
              f"eod={s['eod_score']:.2f} days={s['days_in_state']} "
              f"rank={rank_score(s['eod_score'], s['days_in_state']):.2f}")
    conn.close()


if __name__ == "__main__":
    main()
