"""
notify.py — pluggable notification sinks for alerts (BID_STACKING Phase 3).

Channel-agnostic: an alert is a plain dict; sinks decide how to deliver it.
Start with console; the dashboard channel is the alerts-table row itself (which
the agent always writes). Telegram/email can be added later as new Notifiers
without touching the detector — nothing hardcodes a channel.

Event dict shape (by convention):
    {"kind": "fire"|"resolved", "symbol": str, "severity": float,
     "message": str, "tag": "persisted"|"pulled"|None}
"""

from __future__ import annotations

from typing import Callable


class Notifier:
    """Base sink. Subclass and implement ``notify``."""

    def notify(self, event: dict) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class ConsoleNotifier(Notifier):
    """Print the alert to stdout."""

    def notify(self, event: dict) -> None:
        tag = f" [{event['tag']}]" if event.get("tag") else ""
        kind = str(event.get("kind", "")).upper()
        print(f"  >> BID-STACK {kind}{tag} {event.get('symbol')}: {event.get('message')}")


class CallbackNotifier(Notifier):
    """Adapt any callable into a Notifier (handy for tests / glue)."""

    def __init__(self, fn: Callable[[dict], None]) -> None:
        self.fn = fn

    def notify(self, event: dict) -> None:
        self.fn(event)


class MultiNotifier(Notifier):
    """Fan an event out to several sinks; one failing sink doesn't block others."""

    def __init__(self, *notifiers: Notifier) -> None:
        self.notifiers = list(notifiers)

    def add(self, notifier: Notifier) -> None:
        self.notifiers.append(notifier)

    def notify(self, event: dict) -> None:
        for n in self.notifiers:
            try:
                n.notify(event)
            except Exception as exc:  # noqa: BLE001 — a bad sink shouldn't sink the rest
                print(f"[notify] sink {type(n).__name__} failed: {exc}")
