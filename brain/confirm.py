"""
brain/confirm.py — live confirmation engine (BRAIN_MVP Phase 3).

Consumes the live tick stream for already-gated WATCHING stocks and escalates
them to FLAGGED on SUSTAINED live pressure — never on a single tick. Live depth
alone NEVER promotes a stock that EOD didn't gate: observe_tick is a no-op for
anything not already WATCHING/FLAGGED.

Sustained = confirmation flags present across >= min_ticks ticks spanning
>= min_seconds (so K rapid ticks in one second don't count). On escalation we
bump confidence, store the LIVE evidence separately (live_evidence_json — never
merged with EOD evidence), and log a state_transition with a human reason.

decay_idle() is the other half: WATCHING/FLAGGED stocks with no live pressure
for a while decay toward CANDIDATE (FLAGGED -> WATCHING -> CANDIDATE). Without
decay everything eventually flags and the brain becomes noise.

Highest state is FLAGGED = high-conviction watch candidate, NEVER "confirmed".
All thresholds are UNTUNED placeholders (live depth can't be backtested).
"""

from __future__ import annotations

from collections import deque

import db

# --- UNTUNED placeholders ---
CONFIRM_MIN_TICKS = 3       # >= this many confirming ticks ...
CONFIRM_MIN_SECONDS = 20.0  # ... spanning >= this many seconds = "sustained"
CONFIRM_WINDOW_S = 180.0    # prune confirmations older than this
CONFIDENCE_BUMP = 0.20      # confidence added on escalation
CONFIDENCE_DECAY = 0.15     # confidence removed per idle decay pass
WRITE_COOLDOWN_S = 60.0     # min seconds between FLAGGED-sustain writes per symbol
FLAG_DEMOTE = 0.50          # FLAGGED confidence below this -> WATCHING
WATCH_DEMOTE = 0.20         # WATCHING confidence below this -> CANDIDATE

_LIVE = ("WATCHING", "FLAGGED")


def _confirm_evidence(evidence: dict | None, buf: deque) -> dict:
    e = dict(evidence or {})
    e["confirm_ticks"] = len(buf)
    e["confirm_span_s"] = round(buf[-1] - buf[0], 1) if len(buf) >= 2 else 0.0
    return e


class ConfirmationEngine:
    """Accumulates live confirmations per WATCHING stock; escalates / decays."""

    def __init__(
        self,
        *,
        min_ticks: int = CONFIRM_MIN_TICKS,
        min_seconds: float = CONFIRM_MIN_SECONDS,
        window_s: float = CONFIRM_WINDOW_S,
        confidence_bump: float = CONFIDENCE_BUMP,
        confidence_decay: float = CONFIDENCE_DECAY,
        write_cooldown_s: float = WRITE_COOLDOWN_S,
        flag_demote: float = FLAG_DEMOTE,
        watch_demote: float = WATCH_DEMOTE,
    ) -> None:
        self.min_ticks = min_ticks
        self.min_seconds = min_seconds
        self.window_s = window_s
        self.confidence_bump = confidence_bump
        self.confidence_decay = confidence_decay
        self.write_cooldown_s = write_cooldown_s
        self.flag_demote = flag_demote
        self.watch_demote = watch_demote
        self._confirms: dict[str, deque] = {}     # symbol -> deque[ts]
        self._last_write: dict[str, float] = {}    # symbol -> last FLAGGED-sustain write

    def observe_tick(self, symbol, ts, confirmed, evidence, conn, *, on_flag=None):
        """Fold one tick into a WATCHING/FLAGGED stock's confirmation history.

        Returns the resulting state, or None if the symbol isn't in the live
        lifecycle (live confirms only already-gated names — never promotes).
        """
        if not symbol:
            return None
        st = db.get_state(symbol, conn)
        if st is None or st["state"] not in _LIVE:
            return None  # EOD gates; live never opens a new candidate
        if not confirmed:
            return st["state"]

        buf = self._confirms.setdefault(symbol, deque())
        buf.append(ts)
        cutoff = ts - self.window_s
        while buf and buf[0] < cutoff:
            buf.popleft()
        sustained = (len(buf) >= self.min_ticks
                     and (buf[-1] - buf[0]) >= self.min_seconds)

        if st["state"] == "WATCHING":
            if not sustained:
                return "WATCHING"
            new_conf = min(1.0, (st["confidence"] or 0.0) + self.confidence_bump)
            ev = _confirm_evidence(evidence, buf)
            # store live evidence (separate column) BEFORE the transition
            db.upsert_state({"symbol": symbol, "live_last_confirm_ts": int(ts),
                             "live_evidence_json": ev}, conn)
            db.transition(
                symbol, "FLAGGED",
                f"sustained live confirmation: {len(buf)} ticks over "
                f"{int(buf[-1] - buf[0])}s",
                confidence=new_conf, conn=conn, now=int(ts),
            )
            self._last_write[symbol] = ts
            if on_flag is not None:
                on_flag(symbol, ev)
            return "FLAGGED"

        # already FLAGGED: sustain (refresh evidence + nudge confidence), cooled
        last = self._last_write.get(symbol)
        if last is None or (ts - last) >= self.write_cooldown_s:
            new_conf = min(1.0, (st["confidence"] or 0.0) + self.confidence_bump * 0.5)
            db.upsert_state({"symbol": symbol, "confidence": new_conf,
                             "live_last_confirm_ts": int(ts),
                             "live_evidence_json": _confirm_evidence(evidence, buf),
                             "last_update_ts": int(ts)}, conn)
            self._last_write[symbol] = ts
        return "FLAGGED"

    def decay_idle(self, conn, now, *, idle_s: float) -> dict:
        """Decay WATCHING/FLAGGED stocks with no live pressure for ``idle_s``.

        FLAGGED -> WATCHING and WATCHING -> CANDIDATE when confidence falls
        below the respective floor. Mandatory: a brain that only ratchets up is
        broken.
        """
        out = {"decayed": 0, "demoted": 0}
        for state in _LIVE:
            for st in db.all_in_state(state, conn):
                sym = st["symbol"]
                last = st["live_last_confirm_ts"]
                if last is not None and (now - last) < idle_s:
                    continue  # recently confirmed — still live
                new_conf = max(0.0, (st["confidence"] or 0.0) - self.confidence_decay)
                if st["state"] == "FLAGGED" and new_conf < self.flag_demote:
                    db.transition(sym, "WATCHING",
                                  "live pressure faded; confidence decayed",
                                  confidence=new_conf, conn=conn, now=int(now))
                    out["demoted"] += 1
                elif st["state"] == "WATCHING" and new_conf < self.watch_demote:
                    db.transition(sym, "CANDIDATE",
                                  "live pressure faded; back to candidate",
                                  confidence=new_conf, conn=conn, now=int(now))
                    out["demoted"] += 1
                else:
                    db.upsert_state({"symbol": sym, "confidence": new_conf,
                                     "last_update_ts": int(now)}, conn)
                    out["decayed"] += 1
        conn.commit()
        return out
