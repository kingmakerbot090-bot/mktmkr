"""
test_structural.py — shareholding parser pure functions (STRUCTURAL_MVP P1).

Parsing is the fragile part; these lock the quarter-tag, number cleaning, and
row extraction against a synthetic screener block (no network). Run:
    pytest test_structural.py
    python test_structural.py
"""

from __future__ import annotations

import db
from structural import shareholding as sh

_SAMPLE = """
<div id="quarterly-shp">
<table class="data-table"><thead><tr>
<th class="text"></th><th>Dec 2025</th><th>Mar 2026</th>
</tr></thead><tbody>
<tr><td class="text"><button>Promoters&nbsp;+</button></td><td>47.25%</td><td>47.25%</td></tr>
<tr><td class="text">FIIs&nbsp;+</td><td>33.85%</td><td>32.97%</td></tr>
<tr><td class="text">DIIs&nbsp;+</td><td>15.26%</td><td>16.14%</td></tr>
<tr><td class="text">Public&nbsp;+</td><td>3.64%</td><td>3.64%</td></tr>
<tr><td class="text">No. of Shareholders</td><td>75,779</td><td>73,876</td></tr>
</tbody></table></div>
<div id="yearly-shp"></div>
"""


def test_quarter_tag():
    assert sh._quarter_tag("Mar 2026") == "2026-03"
    assert sh._quarter_tag("Jun 2023") == "2023-06"
    assert sh._quarter_tag("Sep 2024") == "2024-09"
    assert sh._quarter_tag("garbage") is None


def test_num_cleaning():
    assert sh._num("47.25%") == 47.25
    assert sh._num("73,876") == 73876.0
    assert sh._num("") is None
    assert sh._num("-") is None


def test_parse_block_via_monkeypatched_fetch(monkeypatch=None):
    # drive fetch_shareholding's parser by faking the HTTP layer
    class FakeResp:
        status_code = 200
        text = _SAMPLE
        def raise_for_status(self): pass
    class FakeSess:
        def get(self, *a, **k): return FakeResp()
    rows = sh.fetch_shareholding("PHOENIXLTD", session=FakeSess())
    assert len(rows) == 2
    last = rows[-1]
    assert last["quarter"] == "2026-03"
    assert last["promoter_pct"] == 47.25
    assert last["fii_pct"] == 32.97 and last["dii_pct"] == 16.14
    assert last["public_pct"] == 3.64
    assert last["n_public_shareholders"] == 73876
    assert last["free_float_pct"] == 52.75           # 100 - 47.25
    assert last["source"] == "screener"


def test_store_roundtrip():
    conn = db.connect(":memory:"); db.init_db(conn)
    class FakeResp:
        status_code = 200; text = _SAMPLE
        def raise_for_status(self): pass
    class FakeSess:
        def get(self, *a, **k): return FakeResp()
    for r in sh.fetch_shareholding("ABC", session=FakeSess()):
        db.upsert_shareholding(r, conn)
    got = db.get_shareholding("ABC", conn)
    assert len(got) == 2 and got[-1]["quarter"] == "2026-03"
    assert db.latest_shareholding_quarter(conn) == "2026-03"
    # idempotent upsert
    for r in sh.fetch_shareholding("ABC", session=FakeSess()):
        db.upsert_shareholding(r, conn)
    assert len(db.get_shareholding("ABC", conn)) == 2


def test_classify_categories():
    from structural.corp_actions import classify
    assert classify("Preferential issue of warrants") == "PREF_ALLOTMENT"  # preferential wins
    assert classify("Allotment of warrants to promoters") == "WARRANTS"
    assert classify("Bonus issue in ratio 1:1") == "BONUS_SPLIT"
    assert classify("Stock split / sub-division of face value") == "BONUS_SPLIT"
    assert classify("Company bags order worth Rs 500 cr") == "ORDER_WIN"
    assert classify("Change of name of the company") == "NAME_CHANGE"
    assert classify("Unaudited financial results for Q1") == "RESULTS"
    assert classify("Investor presentation") == "OTHER"
    assert classify("") == "OTHER"


def test_corp_date_parsing():
    from structural.corp_actions import _iso_date
    assert _iso_date("06-Jul-2026 18:40:04") == "2026-07-06"
    assert _iso_date("31-DEC-2025") == "2025-12-31"
    assert _iso_date("garbage") is None


def test_deal_parsing_and_dedupe():
    from structural.bulk_block import _parse_deals
    csv = ("Date,Symbol,Security Name,Client Name,Buy/Sell,Quantity Traded,"
           "Trade Price / Wght. Avg. Price,Remarks\n"
           "06-JUL-2026,AARTECH,Aartech,AMJAY IMPEX,BUY,200000,57.05,-\n")
    rows = _parse_deals(csv, "BULK")
    assert len(rows) == 1
    d = rows[0]
    assert d["symbol"] == "AARTECH" and d["deal_type"] == "BULK_BUY"
    assert d["deal_date"] == "2026-07-06" and d["qty"] == 200000 and d["price"] == 57.05
    # dedupe: same deal inserted twice -> one row
    conn = db.connect(":memory:"); db.init_db(conn)
    assert db.insert_deal(d, conn) is True
    assert db.insert_deal(d, conn) is False
    assert len(db.get_deals("AARTECH", conn)) == 1


def test_no_records_block_skipped():
    from structural.bulk_block import _parse_deals
    csv = "Date,Symbol,Security Name,Client Name,Buy/Sell,Quantity Traded,Trade Price\nNO RECORDS,,,,,,\n"
    assert _parse_deals(csv, "BLOCK") == []


def test_corp_event_dedupe():
    conn = db.connect(":memory:"); db.init_db(conn)
    ev = {"symbol": "X", "event_date": "2026-07-06", "category": "PREF_ALLOTMENT",
          "headline": "Preferential allotment", "url": "u", "source": "nse", "fetched_ts": 1}
    assert db.insert_corp_event(ev, conn) is True
    assert db.insert_corp_event(ev, conn) is False
    assert len(db.get_corp_events("X", conn)) == 1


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
