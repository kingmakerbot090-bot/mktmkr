"""
test_confirm.py — brain confirmation engine (BRAIN_MVP Phase 3).

Replays synthetic confirmation ticks: WATCHING -> FLAGGED on sustained pressure,
idle decay/demotion, and the rule that live never promotes a non-gated stock.
Run:
    pytest test_confirm.py
    python test_confirm.py
"""

from __future__ import annotations

import json

import db
from brain.confirm import ConfirmationEngine

EV = {"obi": 0.7, "bidder_div": 0.6}


def _watching(conn, symbol, confidence=0.45):
    db.transition(symbol, "CANDIDATE", "seed", confidence=confidence, conn=conn, now=1)
    db.transition(symbol, "WATCHING", "promote", confidence=confidence, conn=conn, now=2)


def _engine():
    return ConfirmationEngine(min_ticks=3, min_seconds=20, window_s=180,
                              confidence_bump=0.2, confidence_decay=0.15,
                              flag_demote=0.5, watch_demote=0.2)


def test_sustained_confirmation_escalates_to_flagged():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA", confidence=0.45)
    eng = _engine()
    assert eng.observe_tick("AAA", 0, True, EV, conn) == "WATCHING"    # 1 tick
    assert eng.observe_tick("AAA", 10, True, EV, conn) == "WATCHING"   # 2 ticks
    state = eng.observe_tick("AAA", 25, True, EV, conn)                # 3 ticks, span 25>=20
    assert state == "FLAGGED"
    st = db.get_state("AAA", conn)
    assert st["state"] == "FLAGGED"
    assert st["confidence"] == 0.65                                    # 0.45 + 0.20
    assert st["live_evidence_json"] is not None
    ev = json.loads(st["live_evidence_json"])
    assert ev["obi"] == 0.7 and ev["confirm_ticks"] == 3              # live evidence stored
    assert any(t["to_state"] == "FLAGGED" for t in db.get_transitions("AAA", conn=conn))


def test_burst_without_time_span_does_not_escalate():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA")
    eng = _engine()
    # 3 ticks but all within 2s — not "sustained over >= 20s"
    eng.observe_tick("AAA", 0, True, EV, conn)
    eng.observe_tick("AAA", 1, True, EV, conn)
    assert eng.observe_tick("AAA", 2, True, EV, conn) == "WATCHING"
    assert db.get_state("AAA", conn)["state"] == "WATCHING"


def test_live_never_promotes_non_gated_stock():
    conn = db.connect(":memory:"); db.init_db(conn)
    db.transition("CAND", "CANDIDATE", "seed", confidence=0.4, conn=conn, now=1)
    eng = _engine()
    for t in (0, 10, 25, 40, 60):  # lots of confirmations
        eng.observe_tick("CAND", t, True, EV, conn)
    assert db.get_state("CAND", conn)["state"] == "CANDIDATE"   # never escalates
    # and a totally unknown symbol is just ignored
    assert eng.observe_tick("NOPE", 0, True, EV, conn) is None


def test_unconfirmed_ticks_do_not_accumulate():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA")
    eng = _engine()
    for t in (0, 10, 25, 40):
        eng.observe_tick("AAA", t, False, EV, conn)   # confirmed=False
    assert db.get_state("AAA", conn)["state"] == "WATCHING"


def test_idle_watching_decays_to_candidate():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA", confidence=0.30)
    eng = _engine()
    # no confirmations; idle decay 0.30 -> 0.15 < watch_demote 0.20 -> CANDIDATE
    eng.decay_idle(conn, now=10_000, idle_s=300)
    assert db.get_state("AAA", conn)["state"] == "CANDIDATE"
    assert any(t["to_state"] == "CANDIDATE" and "faded" in (t["reason"] or "")
               for t in db.get_transitions("AAA", conn=conn))


def test_idle_flagged_demotes_to_watching():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA", confidence=0.45)
    eng = _engine()
    for t in (0, 10, 25):           # escalate to FLAGGED (conf 0.65)
        eng.observe_tick("AAA", t, True, EV, conn)
    assert db.get_state("AAA", conn)["state"] == "FLAGGED"
    # idle: 0.65 -> 0.50 ; not < flag_demote 0.50 -> stays FLAGGED, just decays
    eng.decay_idle(conn, now=100_000, idle_s=300)
    assert db.get_state("AAA", conn)["state"] == "FLAGGED"
    # idle again: 0.50 -> 0.35 < 0.50 -> demote to WATCHING
    eng.decay_idle(conn, now=200_000, idle_s=300)
    assert db.get_state("AAA", conn)["state"] == "WATCHING"


def test_recently_confirmed_not_decayed():
    conn = db.connect(":memory:"); db.init_db(conn)
    _watching(conn, "AAA", confidence=0.30)
    db.upsert_state({"symbol": "AAA", "live_last_confirm_ts": 9_900}, conn)
    eng = _engine()
    eng.decay_idle(conn, now=10_000, idle_s=300)   # only 100s since confirm < 300
    assert db.get_state("AAA", conn)["state"] == "WATCHING"  # untouched
    assert db.get_state("AAA", conn)["confidence"] == 0.30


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
