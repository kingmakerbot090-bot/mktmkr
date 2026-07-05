"""
chatter/reddit_source.py — collect public Reddit mentions of watchlist stocks.

Read-only praw client over a curated list of Indian-market finance subreddits.
For each new post (and its top-level comments) we run the text through the pure
matcher and write any matched symbols to the mentions store, deduped by Reddit
post/comment id.

Discipline (CHATTER_MVP rules):
  - Public posts only. Read-only. No private subs, no login-walled content.
  - Author ids are hashed in the store; raw usernames are never persisted.
  - praw has its own rate limiting — we do NOT wrap a second naive throttle loop
    around it; the only loop here is the (15-min) collection cadence.

The praw client is INJECTED into RedditCollector, so the whole pipeline is
unit-testable offline with a fake client (no network, no credentials).

Live use needs a registered Reddit "script" app (read-only needs no user login):
    .env:
        REDDIT_CLIENT_ID=...
        REDDIT_CLIENT_SECRET=...
        REDDIT_USER_AGENT=mktmkr-chatter/0.1 by u/yourname
"""

from __future__ import annotations

import time
from typing import Iterable

from db import _maybe_conn
from chatter import store

# Curated public finance subreddits (source_is_finance => short tickers count).
DEFAULT_SUBREDDITS = ["IndianStreetBets", "IndianStockMarket", "DalalStreetTalks"]

SOURCE = "reddit"


def _author_name(author: object) -> str | None:
    """Reddit Redditor -> username; None (deleted) -> None. Hashing is the store's job."""
    if author is None:
        return None
    return getattr(author, "name", None) or str(author)


def _permalink(obj: object) -> str | None:
    p = getattr(obj, "permalink", None)
    if isinstance(p, str) and p.startswith("/"):
        return "https://www.reddit.com" + p
    return p


def _submission_text(sub: object) -> str:
    title = getattr(sub, "title", "") or ""
    body = getattr(sub, "selftext", "") or ""
    return f"{title}\n{body}".strip()


class RedditCollector:
    """Pulls matched mentions from subreddits into the store. Client injected."""

    def __init__(
        self,
        reddit,
        matcher,
        subreddits: Iterable[str] = DEFAULT_SUBREDDITS,
        *,
        source_is_finance: bool = True,
        fetch_comments: bool = True,
        comment_limit: int = 100,
        submission_limit: int | None = None,
    ) -> None:
        self.reddit = reddit
        self.matcher = matcher
        self.subreddits = list(subreddits)
        self.source_is_finance = source_is_finance
        self.fetch_comments = fetch_comments
        self.comment_limit = comment_limit
        self.submission_limit = submission_limit

    def _record(self, source_id, text, author, posted_ts, url, conn) -> int:
        """Match one piece of text and write a mention per matched symbol."""
        symbols = self.matcher.match(text or "", source_is_finance=self.source_is_finance)
        written = 0
        for sym in symbols:
            ok = store.insert_mention(
                {
                    "source": SOURCE, "source_id": str(source_id), "symbol": sym,
                    "raw_text": text, "author": author,
                    "posted_ts": int(posted_ts) if posted_ts else None,
                    "url": url,
                },
                conn=conn,
            )
            written += int(ok)
        return written

    def collect_subreddit(self, name, since_ts, conn) -> tuple[int, int]:
        """Process new submissions (and top-level comments) newer than since_ts.

        ``.new()`` is newest-first, so we stop as soon as we cross the cutoff.
        Returns (items_seen, mentions_written).
        """
        sub = self.reddit.subreddit(name)
        seen = 0
        written = 0
        for s in sub.new(limit=self.submission_limit):
            created = getattr(s, "created_utc", 0) or 0
            if created < since_ts:
                break  # everything older is older still — done with this sub
            seen += 1
            written += self._record(
                s.id, _submission_text(s), _author_name(getattr(s, "author", None)),
                created, _permalink(s), conn,
            )
            if self.fetch_comments:
                written += self._collect_comments(s, since_ts, conn)
        return seen, written

    def _collect_comments(self, submission, since_ts, conn) -> int:
        written = 0
        try:
            submission.comments.replace_more(limit=0)  # drop "load more" stubs
            for i, c in enumerate(submission.comments):  # top-level only
                if i >= self.comment_limit:
                    break
                created = getattr(c, "created_utc", 0) or 0
                if created < since_ts:
                    continue
                written += self._record(
                    c.id, getattr(c, "body", ""), _author_name(getattr(c, "author", None)),
                    created, _permalink(c), conn,
                )
        except Exception as exc:  # noqa: BLE001 — one bad thread shouldn't sink the run
            print(f"[reddit] comments failed for {getattr(submission, 'id', '?')}: {exc}")
        return written

    def run(self, *, since_ts: float | None = None, window_days: float = 7.0,
            conn=None) -> dict:
        """One collection pass over all subreddits, then refresh the aggregates.

        First run should backfill (window_days=7) to build a baseline; later
        polls pass a recent ``since_ts``. Dedupe makes overlapping windows safe.
        """
        if since_ts is None:
            since_ts = time.time() - window_days * 86400
        totals = {"seen": 0, "written": 0, "subreddits": {}}
        with _maybe_conn(conn) as c:
            store.init_chatter(c)
            for name in self.subreddits:
                try:
                    seen, written = self.collect_subreddit(name, since_ts, c)
                except Exception as exc:  # noqa: BLE001
                    print(f"[reddit] r/{name} failed: {exc}")
                    seen, written = 0, 0
                totals["subreddits"][name] = {"seen": seen, "written": written}
                totals["seen"] += seen
                totals["written"] += written
            store.refresh_counts(c)
        return totals

    def poll(self, interval: float = 900, first_window_days: float = 7.0) -> None:
        """Backfill once, then poll forever at ``interval`` seconds (default 15m).

        praw rate-limits itself; this loop is only the collection cadence.
        """
        since = time.time() - first_window_days * 86400
        print(f"[reddit] backfilling last {first_window_days:g}d, then polling every {interval:g}s")
        while True:
            start = time.time()
            try:
                res = self.run(since_ts=since)
                since = start  # next pass: only items newer than this pass began
                print(f"[reddit] pass: {res['seen']} items, {res['written']} new mentions")
            except Exception as exc:  # noqa: BLE001
                print(f"[reddit] pass failed: {exc}")
            time.sleep(interval)


def build_reddit():
    """Build a read-only praw client from .env. Lazy imports (needs creds)."""
    import os
    from pathlib import Path

    import praw
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    cid = os.environ.get("REDDIT_CLIENT_ID")
    csec = os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not csec:
        raise RuntimeError(
            "REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET not set. Register a read-only "
            "'script' app at https://www.reddit.com/prefs/apps and add them to .env."
        )
    ua = os.environ.get("REDDIT_USER_AGENT", "mktmkr-chatter/0.1")
    reddit = praw.Reddit(client_id=cid, client_secret=csec, user_agent=ua)
    reddit.read_only = True
    return reddit


def main() -> None:
    """Live entry point: resolve universe -> matcher -> backfill + poll."""
    import universe
    from chatter import match

    symbols = universe.midsmall_cap_universe()
    matcher = match.build_default_matcher(symbols)
    reddit = build_reddit()
    print(f"[reddit] matcher over {len(symbols)} symbols; subs={DEFAULT_SUBREDDITS}")
    RedditCollector(reddit, matcher).poll()


if __name__ == "__main__":
    main()
