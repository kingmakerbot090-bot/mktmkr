"""
chatter/match.py — map raw social text -> matched NSE symbol(s). PURE.

This is the highest false-positive-risk component in the chatter layer, so the
matching rules are deliberately conservative (the brief: over-invest in tests
here before trusting any real data).

Matching rules, in order of confidence:
  1. Cashtags  ($TICKER) — high confidence, matched in any source.
  2. Company-name aliases — word-boundary match (e.g. "emami" -> EMAMILTD).
  3. Bare tickers — word-boundary match, but GATED by ambiguity:
       - common-English-word tickers (IDEA, CLEAN, ACE, TRENT, ...) NEVER match
         as bare text — only via a cashtag. ("I have a clean idea" must not
         match CLEAN or IDEA.)
       - short tickers (<=4 chars, e.g. KEI, KEC) only match as bare text when
         the source is a finance subreddit/channel (source_is_finance=True);
         otherwise they need a cashtag.
       - longer, unambiguous tickers (>4 chars) match on a word boundary.

Everything is word-boundary anchored, so "RELIANCEINDUSTRIES" does NOT match
RELIANCE, and "thrill" does not match a hypothetical RIL.

The Matcher is configured with a symbol set + alias map + common-word set, so it
is fully testable with controlled inputs and has no import-time network calls.
The real collector builds one from universe.py symbols + SEED_ALIASES.
"""

from __future__ import annotations

import re
from typing import Iterable, Mapping

# NSE tickers that are also common English words / highly ambiguous. These never
# match as bare text — a cashtag is required. SEED — expand as observed.
COMMON_WORD_TICKERS: set[str] = {
    "IDEA", "TRENT", "CLEAN", "ACE", "PAGE", "JUST", "INFO", "ZEE", "DELTA",
    "FORCE", "POWER", "GOLD", "BORO", "RACE", "MAP", "AXIS", "TIME",
}

# Hand-seeded company-name aliases for recognizable names (the collector extends
# this from universe.py for the top watchlist names). Values are lowercased on
# load. Keep aliases to clear company names — a bad alias = false positives.
SEED_ALIASES: dict[str, set[str]] = {
    "RELIANCE": {"reliance industries"},
    "EMAMILTD": {"emami"},
    "BHARTIHEXA": {"bharti hexacom"},
    "ANGELONE": {"angel one", "angel broking"},
    "DIXON": {"dixon technologies"},
    "JKCEMENT": {"jk cement"},
    "MPHASIS": {"mphasis"},
    "ECLERX": {"eclerx"},
    "MEDANTA": {"global health", "medanta"},
    "INDIAMART": {"indiamart", "india mart"},
}

_CASHTAG_RE = re.compile(r"\$([A-Za-z]{1,15})\b")


def _wb_pattern(token: str) -> re.Pattern:
    """Case-insensitive word-boundary pattern for a literal token/phrase."""
    return re.compile(r"\b" + re.escape(token) + r"\b", re.IGNORECASE)


class Matcher:
    """Configurable, pure symbol matcher. No I/O, no global state."""

    def __init__(
        self,
        symbols: Iterable[str],
        aliases: Mapping[str, Iterable[str]] | None = None,
        common_words: Iterable[str] | None = None,
    ) -> None:
        self.symbols = {s.strip().upper() for s in symbols}
        self.common = {c.strip().upper() for c in
                       (common_words if common_words is not None else COMMON_WORD_TICKERS)}

        # alias patterns (only for known symbols)
        self._alias_pats: list[tuple[str, re.Pattern]] = []
        for sym, al in (aliases or {}).items():
            su = sym.strip().upper()
            if su not in self.symbols:
                continue
            for alias in al:
                self._alias_pats.append((su, _wb_pattern(alias.lower())))

        # bare-ticker patterns, split by ambiguity class
        self._safe_pats: list[tuple[str, re.Pattern]] = []   # >4 chars -> plain ok
        self._short_pats: list[tuple[str, re.Pattern]] = []  # <=4 chars -> finance-gated
        for s in self.symbols:
            if s in self.common:
                continue  # cashtag-only; never bare text
            pat = _wb_pattern(s)
            (self._short_pats if len(s) <= 4 else self._safe_pats).append((s, pat))

    def match(self, text: str, source_is_finance: bool = False) -> set[str]:
        """Return the set of symbols mentioned in ``text``.

        ``source_is_finance`` True relaxes the bar for short tickers (the post
        came from a known finance subreddit/channel). It does NOT relax the bar
        for common-word tickers — those always require a cashtag.
        """
        if not text:
            return set()
        found: set[str] = set()

        # 1) cashtags — any source, including common-word/short tickers
        for m in _CASHTAG_RE.finditer(text):
            tk = m.group(1).upper()
            if tk in self.symbols:
                found.add(tk)

        # 2) company-name aliases
        for sym, pat in self._alias_pats:
            if sym not in found and pat.search(text):
                found.add(sym)

        # 3) bare tickers — unambiguous (long) always; short only in finance source
        for sym, pat in self._safe_pats:
            if sym not in found and pat.search(text):
                found.add(sym)
        if source_is_finance:
            for sym, pat in self._short_pats:
                if sym not in found and pat.search(text):
                    found.add(sym)

        return found


def build_default_matcher(symbols: Iterable[str]) -> Matcher:
    """Build a Matcher for ``symbols`` using the seeded aliases + common words.

    Aliases for symbols not in ``symbols`` are ignored. ``symbols`` is normally
    universe.midsmall_cap_universe(), passed by the collector (kept out of here
    so this module stays pure / import-time network-free).
    """
    return Matcher(symbols, SEED_ALIASES, COMMON_WORD_TICKERS)


if __name__ == "__main__":
    demo = build_default_matcher(
        ["RELIANCE", "EMAMILTD", "KEI", "IDEA", "CLEAN", "ACE", "BHARTIHEXA"]
    )
    for t, fin in [
        ("$EMAMILTD multibagger loading", False),
        ("buying emami today", False),
        ("I have a clean idea about reliance", False),
        ("KEI breakout", False),
        ("KEI breakout", True),
        ("$IDEA target 15", False),
    ]:
        print(f"{('fin' if fin else 'web'):>3} | {t!r:45} -> {sorted(demo.match(t, fin))}")
