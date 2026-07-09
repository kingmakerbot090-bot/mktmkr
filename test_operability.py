"""
test_operability.py — operability scoring, pure fns (STRUCTURAL_MVP Phase 3).

Synthetic shareholding/event rows; no store, no network. Run:
    pytest test_operability.py
    python test_operability.py
"""

from __future__ import annotations

import db
from structural import operability as op


def test_float_tightness_monotonic():
    assert op.float_tightness(20) == 1.0        # very tight
    assert op.float_tightness(75) == 0.0        # loose
    assert op.float_tightness(50) == 0.5
    assert op.float_tightness(20) > op.float_tightness(60)
    assert op.float_tightness(None) == 0.0


def test_promoter_conc_and_pledge_kicker():
    assert op.promoter_conc(25) == 0.0
    assert op.promoter_conc(75) == 1.0
    base = op.promoter_conc(60)
    assert op.promoter_conc(60, pledge_pct=40) > base    # pledge adds kicker
    assert op.promoter_conc(None) == 0.0


def test_institution_absence():
    assert op.institution_absence(0, 0) == 1.0           # no counterweight
    assert op.institution_absence(20, 20) == 0.0         # 40% inst -> 0
    assert op.institution_absence(5, 5) > op.institution_absence(15, 10)


def test_alloty_flag_window():
    ev = [{"category": "PREF_ALLOTMENT", "event_date": "2026-05-01"},
          {"category": "RESULTS", "event_date": "2026-06-01"}]
    assert op.alloty_flag(ev, as_of="2026-07-01", window_days=180) == 1.0
    assert op.alloty_flag(ev, as_of="2027-01-01", window_days=180) == 0.0   # too old
    assert op.alloty_flag([{"category": "RESULTS", "event_date": "2026-06-01"}],
                          as_of="2026-07-01") == 0.0
    assert op.alloty_flag([], as_of="2026-07-01") == 0.0


def test_holder_explosion_qoq():
    hist = [{"n_public_shareholders": 2167}, {"n_public_shareholders": 55343}]
    assert op.holder_explosion(hist) > 20                # ~24x jump
    flat = [{"n_public_shareholders": 1000}, {"n_public_shareholders": 1100}]
    assert abs(op.holder_explosion(flat) - 0.10) < 1e-6
    assert op.holder_explosion([{"n_public_shareholders": 500}]) == 0.0  # need 2


def test_operability_blend_excludes_holder_explosion():
    # operability() takes only the 4 legs; holder_explosion is never an input
    legs = {"float_tightness": 1.0, "promoter_conc": 1.0,
            "institution_absence": 1.0, "alloty_flag": 1.0}
    assert op.operability(legs) == 1.0
    # zero legs -> zero, regardless of any distribution activity
    assert op.operability({}) == 0.0


def _seed(conn, symbol, quarters):
    """quarters: list of (quarter, promoter, fii, dii, public, holders)."""
    for q, prom, fii, dii, pub, hold in quarters:
        db.upsert_shareholding({
            "symbol": symbol, "quarter": q, "promoter_pct": prom, "fii_pct": fii,
            "dii_pct": dii, "public_pct": pub, "n_public_shareholders": hold,
            "free_float_pct": round(100 - prom, 2), "source": "t", "fetched_ts": 1,
        }, conn)


def test_score_symbol_operator_vs_genuine():
    conn = db.connect(":memory:"); db.init_db(conn)
    # OPERATOR-like: high promoter, ~no institutions, tight-ish, holders exploding
    _seed(conn, "OPER", [("2025-12", 60, 1.0, 0.2, 38, 50000),
                         ("2026-03", 60, 1.0, 0.2, 38, 140000)])
    db.insert_corp_event({"symbol": "OPER", "event_date": "2026-06-15",
                          "category": "PREF_ALLOTMENT", "headline": "pref",
                          "source": "t", "fetched_ts": 1}, conn)
    # GENUINE-like: institution-heavy (PHOENIX shape)
    _seed(conn, "GENU", [("2025-12", 47, 33, 16, 4, 75000),
                         ("2026-03", 47, 33, 16, 4, 74000)])

    o = op.score_symbol("OPER", conn, as_of="2026-07-01")
    g = op.score_symbol("GENU", conn, as_of="2026-07-01")
    assert o.operability > g.operability                 # operator ranks higher
    assert o.components["alloty_flag"] == 1.0            # pref allotment caught
    assert g.components["institution_absence"] < 0.2     # 49% inst -> low
    assert o.holder_explosion > 1.0                      # 50k->140k = +1.8
    # ranking places OPER above GENU
    ranked = op.rank_operability(conn)
    assert ranked[0].symbol == "OPER"


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t(); print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1; print(f"FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1; print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests)-failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    raise SystemExit(_run_all())
