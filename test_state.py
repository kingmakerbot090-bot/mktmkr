"""
test_state.py — unit tests for the brain state store (BRAIN_MVP Phase 1).

Storage + audit layer only (no state-machine policy). Deterministic: timestamps
are injected via ``now=``. Run:
    pytest test_state.py
    python test_state.py
"""

from __future__ import annotations

import json

import db


def _fresh():
    conn = db.connect(":memory:")
    db.init_db(conn)
    return conn


def test_tables_created():
    conn = _fresh()
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "stock_state" in names
    assert "state_transitions" in names


def test_first_transition_creates_row_and_audit():
    conn = _fresh()
    row = db.transition("ABC", "CANDIDATE", "EOD composite 3.1 > discovery cut",
                        confidence=0.4, conn=conn, now=1000)
    assert row["state"] == "CANDIDATE"
    assert row["confidence"] == 0.4
    assert row["entered_state_ts"] == 1000 and row["last_update_ts"] == 1000
    assert row["days_in_state"] == 0 and row["decay_clock"] == 0

    audit = db.get_transitions("ABC", conn=conn)
    assert len(audit) == 1
    assert audit[0]["from_state"] is None      # came from UNIVERSE
    assert audit[0]["to_state"] == "CANDIDATE"
    assert audit[0]["confidence"] == 0.4
    assert audit[0]["ts"] == 1000
    assert "discovery" in audit[0]["reason"]


def test_confidence_carries_over_when_not_given():
    conn = _fresh()
    db.transition("ABC", "CANDIDATE", "seed", confidence=0.5, conn=conn, now=1)
    row = db.transition("ABC", "WATCHING", "promoted", conn=conn, now=2)
    assert row["confidence"] == 0.5  # carried from the prior state


def test_upsert_patches_without_changing_state():
    conn = _fresh()
    db.transition("ABC", "CANDIDATE", "seed", confidence=0.3, conn=conn, now=1)
    db.upsert_state({"symbol": "ABC", "confidence": 0.9, "eod_score": 4.2}, conn=conn)
    row = db.get_state("ABC", conn=conn)
    assert row["state"] == "CANDIDATE"     # unchanged
    assert row["confidence"] == 0.9 and row["eod_score"] == 4.2
    # upsert must not have written an audit row
    assert len(db.get_transitions("ABC", conn=conn)) == 1


def test_json_columns_serialize_dicts():
    conn = _fresh()
    sig = {"volume_z": 5.5, "delivery_jump": 3.9, "pv_divergence": 2.8}
    db.transition("ABC", "CANDIDATE", "seed", conn=conn, now=1)
    db.upsert_state({"symbol": "ABC", "eod_signature_json": sig}, conn=conn)
    row = db.get_state("ABC", conn=conn)
    assert isinstance(row["eod_signature_json"], str)
    assert json.loads(row["eod_signature_json"])["volume_z"] == 5.5


def test_all_in_state_filters_and_orders_by_confidence():
    conn = _fresh()
    db.transition("LOW", "WATCHING", "x", confidence=0.2, conn=conn, now=1)
    db.transition("HIGH", "WATCHING", "x", confidence=0.8, conn=conn, now=1)
    db.transition("MID", "WATCHING", "x", confidence=0.5, conn=conn, now=1)
    db.transition("OTHER", "CANDIDATE", "x", confidence=0.9, conn=conn, now=1)

    watching = db.all_in_state("WATCHING", conn=conn)
    assert [r["symbol"] for r in watching] == ["HIGH", "MID", "LOW"]
    assert all(r["state"] == "WATCHING" for r in watching)
    assert "OTHER" not in [r["symbol"] for r in watching]


def test_transition_chain_resets_and_audits():
    conn = _fresh()
    db.transition("ABC", "CANDIDATE", "gated by EOD", confidence=0.4, conn=conn, now=100)
    db.transition("ABC", "WATCHING", "top-N promote", confidence=0.45, conn=conn, now=200)
    row = db.transition("ABC", "FLAGGED", "sustained live confirm", confidence=0.7,
                        conn=conn, now=300)

    assert row["state"] == "FLAGGED"
    assert row["entered_state_ts"] == 300      # reset on each transition
    assert row["days_in_state"] == 0

    audit = db.get_transitions("ABC", conn=conn)  # newest first
    assert [a["to_state"] for a in audit] == ["FLAGGED", "WATCHING", "CANDIDATE"]
    assert audit[0]["from_state"] == "WATCHING"
    assert audit[-1]["from_state"] is None


def test_decay_sink_states_allowed():
    conn = _fresh()
    db.transition("ABC", "FLAGGED", "x", confidence=0.7, conn=conn, now=1)
    db.transition("ABC", "COOLING", "live pressure faded", confidence=0.6, conn=conn, now=2)
    db.transition("ABC", "EXPIRED", "below floor M days", confidence=0.1, conn=conn, now=3)
    assert db.get_state("ABC", conn=conn)["state"] == "EXPIRED"


def test_unknown_state_rejected():
    conn = _fresh()
    try:
        db.transition("ABC", "CONFIRMED", "should never exist", conn=conn, now=1)
    except ValueError:
        return
    raise AssertionError("expected ValueError for unknown state 'CONFIRMED'")


def test_get_state_missing_is_none():
    conn = _fresh()
    assert db.get_state("NOPE", conn=conn) is None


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
