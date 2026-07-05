"""
test_chatter.py — unit tests for the chatter matcher + store (CHATTER_MVP P1).

The matcher is the highest false-positive-risk component, so it gets the bulk of
the tests, including a hand-curated "tricky" list of common-word tickers that
must NOT match as bare text. Run:
    pytest test_chatter.py
    python test_chatter.py
"""

from __future__ import annotations

import db
from chatter import match, store

# Controlled universe for deterministic matcher tests.
SYMS = {"RELIANCE", "EMAMILTD", "KEI", "KEC", "IDEA", "CLEAN", "ACE", "TRENT",
        "BHARTIHEXA"}
ALIASES = {"EMAMILTD": {"emami"}, "BHARTIHEXA": {"bharti hexacom"},
           "RELIANCE": {"reliance industries"}}
COMMON = {"IDEA", "CLEAN", "ACE", "TRENT"}


def _m():
    return match.Matcher(SYMS, ALIASES, COMMON)


# ---------------- matcher: positive cases ----------------

def test_cashtag_matches():
    assert _m().match("$EMAMILTD multibagger loading") == {"EMAMILTD"}


def test_cashtag_case_insensitive():
    assert _m().match("$reliance to the moon") == {"RELIANCE"}


def test_company_alias_match():
    assert _m().match("buying emami today") == {"EMAMILTD"}
    assert _m().match("EMAMI looks strong") == {"EMAMILTD"}


def test_long_ticker_matches_plain_any_source():
    assert _m().match("reliance up 5%", source_is_finance=False) == {"RELIANCE"}


def test_multi_symbol_post():
    got = _m().match("$EMAMILTD and reliance both mooning")
    assert got == {"EMAMILTD", "RELIANCE"}


def test_multiword_alias():
    assert _m().match("bharti hexacom listing pop") == {"BHARTIHEXA"}


# ---------------- matcher: short-ticker finance gating ----------------

def test_short_ticker_needs_finance_source_or_cashtag():
    m = _m()
    assert m.match("KEI breakout", source_is_finance=False) == set()
    assert m.match("KEI breakout", source_is_finance=True) == {"KEI"}
    assert m.match("$KEI breakout", source_is_finance=False) == {"KEI"}  # cashtag overrides


# ---------------- matcher: common-word tickers (the FP danger) ----------------

def test_common_word_tickers_never_match_bare_text():
    m = _m()
    # even in a finance source, these must require a cashtag
    assert m.match("I have a clean idea", source_is_finance=True) == set()
    assert m.match("just ace the exam today", source_is_finance=True) == set()
    assert m.match("the trent river is lovely", source_is_finance=True) == set()


def test_common_word_tickers_match_with_cashtag():
    m = _m()
    assert m.match("$IDEA target 15") == {"IDEA"}
    assert m.match("$CLEAN science looks good") == {"CLEAN"}


def test_tricky_false_positive_list():
    # hand-curated innocuous sentences — expect ZERO matches (finance source on,
    # to prove the common-word guard holds even there).
    m = _m()
    tricky = [
        "clean your room before you trade",
        "what a great idea for the weekend",
        "ace pilot lands safely",
        "power and force are physics terms",
        "i should clean and reset",
        "just chilling, no plans",
    ]
    for t in tricky:
        assert m.match(t, source_is_finance=True) == set(), t


# ---------------- matcher: word-boundary safety ----------------

def test_word_boundary_no_substring_match():
    m = _m()
    assert m.match("RELIANCEINDUSTRIES merged entity") == set()  # no boundary
    assert m.match("prekei stuff", source_is_finance=True) == set()  # 'kei' inside word


def test_empty_text():
    assert _m().match("") == set()
    assert _m().match(None) == set()


def test_default_matcher_knows_real_common_words():
    # CLEAN and ACE are real NSE tickers in our universe AND English words.
    d = match.build_default_matcher(["CLEAN", "ACE", "RELIANCE", "EMAMILTD"])
    assert d.match("clean science is the future", source_is_finance=True) == set()
    assert d.match("$CLEAN") == {"CLEAN"}
    assert d.match("reliance industries report", source_is_finance=False) == {"RELIANCE"}


# ---------------- store: dedupe / privacy / aggregation ----------------

def _store_conn():
    conn = db.connect(":memory:")
    store.init_chatter(conn)
    return conn


def test_store_tables_created():
    conn = _store_conn()
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"mentions", "mention_counts"} <= names


def test_insert_and_dedupe():
    conn = _store_conn()
    row = {"source": "reddit", "source_id": "p1", "symbol": "EMAMILTD",
           "raw_text": "$EMAMILTD go", "author": "spammer1",
           "posted_ts": 1_750_000_000, "url": "http://r/x"}
    assert store.insert_mention(row, conn=conn) is True
    assert store.insert_mention(row, conn=conn) is False        # exact dup ignored
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1


def test_same_post_different_symbol_allowed():
    conn = _store_conn()
    base = {"source": "reddit", "source_id": "p9", "author": "u",
            "posted_ts": 1_750_000_000}
    store.insert_mention({**base, "symbol": "EMAMILTD"}, conn=conn)
    store.insert_mention({**base, "symbol": "RELIANCE"}, conn=conn)
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1
    assert len(store.get_mentions("RELIANCE", conn=conn)) == 1


def test_author_is_hashed_never_raw():
    conn = _store_conn()
    store.insert_mention({"source": "reddit", "source_id": "p2", "symbol": "KEI",
                          "author": "RealUser42", "posted_ts": 1_750_000_000}, conn=conn)
    row = store.get_mentions("KEI", conn=conn)[0]
    assert "author" not in row                       # no raw column
    assert row["author_hash"] and row["author_hash"] != "RealUser42"
    assert row["author_hash"] == store.hash_author("RealUser42")


def test_hash_author_deterministic_and_distinct():
    assert store.hash_author("bob") == store.hash_author("bob")
    assert store.hash_author("bob") != store.hash_author("alice")
    assert store.hash_author(None) is None


def test_refresh_counts_aggregates():
    conn = _store_conn()
    ts = 1_750_000_000  # a fixed hour
    for i, author in enumerate(["a", "b", "a"]):  # 3 posts, 2 unique authors
        store.insert_mention({"source": "reddit", "source_id": f"c{i}",
                              "symbol": "KEI", "author": author,
                              "posted_ts": ts}, conn=conn)
    store.refresh_counts(conn=conn)
    counts = store.get_counts("KEI", conn=conn)
    assert len(counts) == 1
    assert counts[0]["count"] == 3
    assert counts[0]["unique_authors"] == 2


def test_missing_required_field_raises():
    conn = _store_conn()
    try:
        store.insert_mention({"source": "reddit", "symbol": "KEI"}, conn=conn)
    except ValueError:
        return
    raise AssertionError("expected ValueError for missing source_id")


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
