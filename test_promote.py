"""
test_promote.py — brain promotion engine (BRAIN_MVP Phase 2).

Pure scoring math + an integration run over a synthetic scores table. Run:
    pytest test_promote.py
    python test_promote.py
"""

from __future__ import annotations

import pandas as pd

import db
from brain import promote


# ----------------------------- pure math -----------------------------

def test_seed_confidence():
    assert promote.seed_confidence(1.0, threshold=2.0) == 0.0      # below gate
    assert promote.seed_confidence(2.5, threshold=2.0, scale=5.0) == 0.5
    assert promote.seed_confidence(10.0, threshold=2.0, scale=5.0) == 1.0  # capped


def test_rank_score_rewards_persistence():
    # a persistent lower-score stock outranks a fresh higher-score one
    persistent = promote.rank_score(3.0, days_in_state=6)   # 3.0 * (1 + .15*6) = 5.7
    fresh = promote.rank_score(3.5, days_in_state=0)         # 3.5
    assert persistent > fresh


def test_rank_score_caps_days():
    assert promote.rank_score(1.0, 100) == promote.rank_score(1.0, promote.PERSISTENCE_CAP)


def test_decay_step_and_floor():
    assert abs(promote.decay_step(0.30, step=0.25) - 0.05) < 1e-9  # float-safe
    assert promote.decay_step(0.10, step=0.25) == 0.0       # floored at 0
    assert promote.should_cool(0.05, floor=0.10) is True
    assert promote.should_cool(0.20, floor=0.10) is False


# ----------------------------- integration -----------------------------

def _seed_scores(conn, date, rows):
    """rows: list of (symbol, composite)."""
    for sym, comp in rows:
        db.upsert_score({"symbol": sym, "date": date, "composite": comp,
                         "volume_z": comp, "delivery_jump": 1.0, "pv_divergence": 0.0,
                         "rank": 0}, conn)


def test_gated_stocks_become_candidates_and_top_n_watching():
    conn = db.connect(":memory:"); db.init_db(conn)
    _seed_scores(conn, "2026-06-25", [
        ("STRONG", 5.0), ("MID", 2.5), ("WEAK", 1.0),  # WEAK below 2.0 gate
    ])
    s = promote.run_promotion(conn, target_date="2026-06-25",
                              discovery_threshold=2.0, top_n=1, now=1000)
    assert s["candidates_new"] == 2          # STRONG, MID gated; WEAK not
    assert db.get_state("WEAK", conn) is None
    # top_n=1 -> STRONG promoted to WATCHING, MID stays CANDIDATE
    assert db.get_state("STRONG", conn)["state"] == "WATCHING"
    assert db.get_state("MID", conn)["state"] == "CANDIDATE"
    # audit trail recorded
    assert any(t["to_state"] == "WATCHING" for t in db.get_transitions("STRONG", conn=conn))


def test_persistence_outranks_higher_one_day_spike():
    conn = db.connect(":memory:"); db.init_db(conn)
    # pre-existing persistent candidate
    db.transition("PERSIST", "CANDIDATE", "seed", confidence=0.6, conn=conn, now=1)
    db.upsert_state({"symbol": "PERSIST", "eod_score": 3.0, "days_in_state": 5}, conn)
    _seed_scores(conn, "2026-06-25", [("PERSIST", 3.0), ("SPIKE", 3.5)])
    promote.run_promotion(conn, target_date="2026-06-25",
                          discovery_threshold=2.0, top_n=1, now=1000)
    # PERSIST (3.0, 6 days) outranks SPIKE (3.5, 0 days) -> gets the single slot
    assert db.get_state("PERSIST", conn)["state"] == "WATCHING"
    assert db.get_state("SPIKE", conn)["state"] == "CANDIDATE"


def test_vanished_signature_decays_and_cools():
    conn = db.connect(":memory:"); db.init_db(conn)
    db.transition("GONE", "CANDIDATE", "seed", confidence=0.30, conn=conn, now=1)
    db.upsert_state({"symbol": "GONE", "eod_score": 3.0}, conn)
    # new scan: GONE absent (signature vanished), only NEW is gated
    _seed_scores(conn, "2026-06-26", [("NEW", 4.0)])
    promote.run_promotion(conn, target_date="2026-06-26",
                          discovery_threshold=2.0, top_n=50, now=2000)
    # 0.30 - 0.25 = 0.05 < 0.10 floor -> COOLING
    assert db.get_state("GONE", conn)["state"] == "COOLING"
    assert any(t["to_state"] == "COOLING" for t in db.get_transitions("GONE", conn=conn))


def test_reaffirm_increments_persistence():
    conn = db.connect(":memory:"); db.init_db(conn)
    db.transition("KEEP", "CANDIDATE", "seed", confidence=0.5, conn=conn, now=1)
    db.upsert_state({"symbol": "KEEP", "eod_score": 2.5, "days_in_state": 2}, conn)
    _seed_scores(conn, "2026-06-26", [("KEEP", 2.6)])
    promote.run_promotion(conn, target_date="2026-06-26",
                          discovery_threshold=2.0, top_n=0, now=2000)  # top_n=0: no promote
    st = db.get_state("KEEP", conn)
    assert st["days_in_state"] == 3          # 2 -> 3
    assert st["eod_score"] == 2.6            # evidence refreshed
    assert st["state"] == "CANDIDATE"


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    raise SystemExit(_run_all())
