"""
test_reddit_source.py — Reddit collector pipeline, offline (fake praw client).

No network, no credentials: a fake Reddit yields synthetic submissions/comments
so we can verify matching, top-level comment pulling, the time-window cutoff, and
dedupe on re-poll. Run:
    pytest test_reddit_source.py
    python test_reddit_source.py
"""

from __future__ import annotations

import db
from chatter import match, store
from chatter.reddit_source import RedditCollector


# ---- fake praw objects (minimal interface the collector touches) ----

class FakeComments:
    def __init__(self, top):
        self._top = top
    def replace_more(self, limit=0):
        return None
    def __iter__(self):
        return iter(self._top)


class FakeComment:
    def __init__(self, id, body, created_utc, author):
        self.id = id; self.body = body
        self.created_utc = created_utc; self.author = author
        self.permalink = f"/r/x/comments/{id}"


class FakeSubmission:
    def __init__(self, id, title, created_utc, author, selftext="", comments=None):
        self.id = id; self.title = title; self.selftext = selftext
        self.created_utc = created_utc; self.author = author
        self.permalink = f"/r/x/comments/{id}"
        self.comments = FakeComments(comments or [])


class FakeSubreddit:
    def __init__(self, submissions):
        # praw's .new() is newest-first
        self._subs = sorted(submissions, key=lambda s: s.created_utc, reverse=True)
    def new(self, limit=None):
        return iter(self._subs if limit is None else self._subs[:limit])


class FakeReddit:
    def __init__(self, submissions):
        self._sub = FakeSubreddit(submissions)
    def subreddit(self, name):
        return self._sub


SYMS = {"EMAMILTD", "RELIANCE", "KEI", "IDEA", "CLEAN"}
NOW = 1_750_000_000
DAY = 86400


def _collector(submissions):
    matcher = match.Matcher(SYMS, {"EMAMILTD": {"emami"}}, {"IDEA", "CLEAN"})
    return RedditCollector(FakeReddit(submissions), matcher, ["IndianStreetBets"])


def test_matches_submission_and_comment():
    subs = [FakeSubmission(
        "s1", "$EMAMILTD multibagger", NOW, "u1",
        comments=[FakeComment("c1", "buying reliance here", NOW, "u2")],
    )]
    conn = db.connect(":memory:")
    res = _collector(subs).run(since_ts=NOW - DAY, conn=conn)
    assert res["written"] == 2
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1
    assert len(store.get_mentions("RELIANCE", conn=conn)) == 1


def test_short_ticker_matches_in_finance_source():
    # bare "KEI" (short ticker) with no cashtag — should match because the
    # collector marks reddit finance subs as source_is_finance=True.
    subs = [FakeSubmission("s1", "KEI looks ready to run", NOW, "u1")]
    conn = db.connect(":memory:")
    _collector(subs).run(since_ts=NOW - DAY, conn=conn)
    assert len(store.get_mentions("KEI", conn=conn)) == 1


def test_common_word_not_matched_without_cashtag():
    subs = [FakeSubmission("s1", "i have a clean idea for the weekend", NOW, "u1")]
    conn = db.connect(":memory:")
    res = _collector(subs).run(since_ts=NOW - DAY, conn=conn)
    assert res["written"] == 0


def test_window_cutoff_skips_old_posts():
    subs = [
        FakeSubmission("recent", "$EMAMILTD now", NOW, "u1"),
        FakeSubmission("old", "$RELIANCE ages ago", NOW - 10 * DAY, "u2"),
    ]
    conn = db.connect(":memory:")
    res = _collector(subs).run(since_ts=NOW - 7 * DAY, conn=conn)  # 7-day window
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1
    assert len(store.get_mentions("RELIANCE", conn=conn)) == 0   # outside window
    assert res["seen"] == 1


def test_old_comment_skipped_recent_submission_kept():
    subs = [FakeSubmission(
        "s1", "$EMAMILTD", NOW, "u1",
        comments=[FakeComment("cold", "$RELIANCE", NOW - 10 * DAY, "u2")],
    )]
    conn = db.connect(":memory:")
    _collector(subs).run(since_ts=NOW - 7 * DAY, conn=conn)
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1
    assert len(store.get_mentions("RELIANCE", conn=conn)) == 0   # old comment dropped


def test_rerun_dedupes():
    subs = [FakeSubmission(
        "s1", "$EMAMILTD", NOW, "u1",
        comments=[FakeComment("c1", "reliance", NOW, "u2")],
    )]
    coll = _collector(subs)
    conn = db.connect(":memory:")
    first = coll.run(since_ts=NOW - DAY, conn=conn)
    second = coll.run(since_ts=NOW - DAY, conn=conn)   # same data again
    assert first["written"] == 2
    assert second["written"] == 0                      # all deduped
    assert len(store.get_mentions("EMAMILTD", conn=conn)) == 1


def test_refresh_counts_populated_after_run():
    subs = [FakeSubmission("s1", "$EMAMILTD", NOW, "u1"),
            FakeSubmission("s2", "emami buy", NOW, "u2")]
    conn = db.connect(":memory:")
    _collector(subs).run(since_ts=NOW - DAY, conn=conn)
    counts = store.get_counts("EMAMILTD", conn=conn)
    assert counts and counts[0]["count"] == 2 and counts[0]["unique_authors"] == 2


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
