"""Server-side cache for the live contract Activity widget (issue #231).

An open instance drawer refreshed the Attempt Archive on every poll cycle
(2-3 ``attempts export`` execs per viewer every 5 s), piling up in the
Worker's container. The Status Snapshot the poller already reads carries a
cheap change signal for the running attempt; this module retains only the
last *verified* rendered Activity view so an idle attempt costs no exports:

- keyed by ``(instance, container, attempt_id)``, invalidated when the
  container or the Attempt is replaced (the key changes);
- the change signal is the snapshot's ``current_attempt`` (``attempt_id``,
  ``last_activity_at``, ``native_phase`` and the ``turns`` / ``tool_calls``
  figures); missing or stale fields are never proof of inactivity;
- torn reads are discarded and never replace the last good result; raw tar
  bytes are never retained, only derived rows and preview members;
- elapsed-time text is refreshed independently of the cached data: the
  cached rows and files re-render with a fresh clock, so no export is
  needed to keep the ages live.

This amends ADR 0014 (the Sealed-only rule for raw archives stays intact)
and ADR 0017 (the "two exports per poll cycle" consequence no longer
holds). The per-container export single-flight lives in the gateway; the
per-key refresh locks here make N concurrent viewers share one refresh.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

#: Bound for the retained Activity views, so a long-lived dashboard never
#: grows it without limit (mirrors the action-mode bound).
ACTIVITY_CACHE_LIMIT = 256

_UNKNOWN_TEXTS = {"unknown", "unavailable", "not applicable", "n/a", "", None}


def _figure_text(value: Any) -> str:
    """The display text of a figure view, or ``"unknown"`` when absent."""
    try:
        text = value.text
    except AttributeError:
        return "unknown"
    if not isinstance(text, str) or not text:
        return "unknown"
    return text


def activity_signal(current: Any) -> tuple[tuple, bool]:
    """The cheap change signal for one snapshot ``current_attempt``.

    Returns ``(signal, complete)``: ``signal`` is
    ``(attempt_id, last_activity_at, native_phase, turns, tool_calls)`` and
    ``complete`` is true only when every field proves liveness (known
    attempt, a present timestamp, a known phase, a fresh section, and at
    least one known count figure). Missing or stale fields are never proof
    of inactivity, so an incomplete signal only throttles by the Activity
    interval and never skips exports on signal equality. Never raises.
    """
    try:
        attempt_id = current.attempt_id
        last_activity_at = current.last_activity_at
        native_phase = current.native_phase
        gauge = current.gauge
        figures = current.figures
    except AttributeError:
        return ((None,), False)
    try:
        turns_text = _figure_text(getattr(gauge, "turns", None))
    except Exception:
        turns_text = "unknown"
    tool_text = "unknown"
    try:
        for item in figures or ():
            try:
                name = item.name
            except AttributeError:
                continue
            if name == "tool_calls":
                tool_text = _figure_text(getattr(item, "figure", None))
                break
    except Exception:
        tool_text = "unknown"
    try:
        stale = bool(current.freshness.stale)
    except Exception:
        stale = True
    signal = (attempt_id, last_activity_at, native_phase, turns_text, tool_text)
    complete = (
        isinstance(attempt_id, str)
        and bool(attempt_id)
        and attempt_id != "unknown"
        and isinstance(last_activity_at, str)
        and bool(last_activity_at)
        and isinstance(native_phase, str)
        and bool(native_phase)
        and native_phase != "unknown"
        and not stale
        and (
            turns_text not in _UNKNOWN_TEXTS or tool_text not in _UNKNOWN_TEXTS
        )
        and not (
            turns_text in _UNKNOWN_TEXTS and tool_text in _UNKNOWN_TEXTS
        )
    )
    return (signal, bool(complete))


@dataclass
class CachedActivity:
    """The last verified Activity view for one key."""

    signal: tuple
    complete: bool
    built_at: float
    activity: Any = None
    files: dict[str, bytes] = field(default_factory=dict)
    file_error: str | None = None
    time_unknown: bool = False


class ContractActivityCache:
    """Retained Activity views with per-key refresh locks.

    ``clock`` is the monotonic seconds source (injectable in tests).
    ``get``/``set`` never raise; a bad key reads as a miss.
    """

    def __init__(self, clock: Any = None) -> None:
        self._entries: dict[tuple, CachedActivity] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._clock = clock if clock is not None else time.monotonic

    def lock_for(self, key: tuple) -> asyncio.Lock:
        """One refresh lock per Activity key; concurrent viewers share it."""
        try:
            existing = self._locks.get(key)
        except TypeError:
            return asyncio.Lock()
        if existing is None:
            existing = asyncio.Lock()
            try:
                self._locks[key] = existing
            except TypeError:
                pass
        return existing

    def get(self, key: tuple) -> CachedActivity | None:
        """The retained view for one key, or None on a miss. Never raises."""
        try:
            return self._entries.get(key)
        except Exception:
            return None

    def set(
        self,
        key: tuple,
        signal: tuple,
        complete: bool,
        activity: Any,
        files: dict[str, bytes] | None,
        file_error: str | None = None,
        time_unknown: bool = False,
    ) -> None:
        """Retain one verified view, evicting the oldest first. Never raises."""
        try:
            now = float(self._clock())
        except Exception:
            now = 0.0
        try:
            snapshot = dict(files) if files else {}
        except Exception:
            snapshot = {}
        entry = CachedActivity(
            signal=signal,
            complete=bool(complete),
            built_at=now,
            activity=activity,
            files=snapshot,
            file_error=file_error,
            time_unknown=bool(time_unknown),
        )
        try:
            if key not in self._entries and len(self._entries) >= ACTIVITY_CACHE_LIMIT:
                self._entries.pop(next(iter(self._entries)))
            self._entries[key] = entry
        except Exception:
            pass

    def clear(self) -> None:
        """Forget every retained view (tests only)."""
        self._entries.clear()

    def age(self, key: tuple) -> float | None:
        """Seconds since one key was retained, or None on a miss."""
        entry = self.get(key)
        if entry is None:
            return None
        try:
            return max(0.0, float(self._clock()) - float(entry.built_at))
        except Exception:
            return None
