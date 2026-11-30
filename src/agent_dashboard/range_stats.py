"""Per-instance attempt statistics: the drawer's range model.

The fleet overview panel's per-instance figures live in the instance drawer
instead: a card whose range selector offers presets (``24h``/``7d``/``30d``/
``90d``/``All``) plus an activity strip of attempts per UTC day over the last
90 days. Clicking a day selects that day, dragging across days selects a
range. This module is the framework-free range model behind the card:

- :class:`RangeSpec`: the active range (a preset or an inclusive UTC date
  span), with its query encoding, human label and history-page query;
- :func:`parse_range` / :func:`parse_cookie`: explicit query params win,
  otherwise the remembered cookie value, otherwise the default ``30d``;
- :func:`apply_range`: cut a cap-``all`` contract history result down to the
  range (attempts without a parseable start count only under ``all``);
- :func:`day_strip`: the 90-day activity strip, oldest day first.

Counting matches the overview panel (``overview.summarize_contract_instance``):
every summary counts, including runs without a usable start (they group
under ``all`` but never on the strip), so the card and the panel can never
drift apart.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qsl, urlencode

from .contract_history import (
    ContractAttempt,
    ContractHistoryResult,
    apply_contract_range,
    contract_day_strip,
)

#: Range presets in selector order.
PRESETS = ("24h", "7d", "30d", "90d", "all")

#: The default range when neither the query nor the cookie names one.
DEFAULT_PRESET = "30d"

#: Cutoff in days per preset (``all`` means no cutoff).
PRESET_DAYS = {"24h": 1.0, "7d": 7.0, "30d": 30.0, "90d": 90.0}

#: Human labels for the presets.
PRESET_LABELS = {
    "24h": "last 24 hours",
    "7d": "last 7 days",
    "30d": "last 30 days",
    "90d": "last 90 days",
    "all": "all time",
}

#: Activity strip span in UTC days, ending today.
STRIP_DAYS = 90

#: Cookie remembering the chosen range across instances and drawer reopenings.
COOKIE_NAME = "attempt_range"

#: Cookie remembering the fleet overview panel's range, kept apart from the
#: drawer's so picking one never moves the other.
FLEET_COOKIE_NAME = "fleet_range"

#: How long the remembered range lives (one year).
COOKIE_MAX_AGE = 31536000


@dataclass(frozen=True)
class RangeSpec:
    """The card's active range: a preset or an inclusive UTC date span."""

    preset: str = DEFAULT_PRESET
    start: date | None = None
    end: date | None = None

    @property
    def is_custom(self) -> bool:
        """Whether this is a strip-picked date span rather than a preset."""
        return self.start is not None and self.end is not None

    @property
    def query(self) -> str:
        """The cookie/query encoding of this range."""
        if self.is_custom:
            assert self.start is not None and self.end is not None
            return urlencode({"from": self.start.isoformat(), "to": self.end.isoformat()})
        return urlencode({"preset": self.preset})

    @property
    def label(self) -> str:
        """The human label, e.g. ``last 7 days`` or ``1 Oct – 15 Oct 2026``."""
        if self.is_custom:
            assert self.start is not None and self.end is not None
            if self.start == self.end:
                return _fmt_day_year(self.start)
            if self.start.year == self.end.year:
                return (
                    f"{self.start.day} {self.start:%b}"
                    f" – {self.end.day} {self.end:%b %Y}"
                )
            return f"{_fmt_day_year(self.start)} – {_fmt_day_year(self.end)}"
        return PRESET_LABELS[self.preset]

    @property
    def history_window(self) -> str:
        """The history-page query string for exactly this range.

        The history page understands the same encoding as this card
        (``preset=…`` or ``from=…&to=…``), so the link keeps the exact
        range.
        """
        return self.query


def _fmt_day_year(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _parse_day(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def parse_range(params: Mapping[str, str]) -> RangeSpec:
    """Parse an explicit range from query params (or a decoded cookie mapping).

    A valid ``from``/``to`` date pair wins over ``preset``; anything invalid
    falls back to the default preset, never to an empty range.
    """
    get = params.get
    start = _parse_day(get("from"))
    end = _parse_day(get("to"))
    if start is not None and end is not None:
        if start > end:
            start, end = end, start
        return RangeSpec(preset="", start=start, end=end)
    preset = get("preset", DEFAULT_PRESET)
    if preset not in PRESETS:
        preset = DEFAULT_PRESET
    return RangeSpec(preset=preset)


def parse_cookie(raw: str | None) -> RangeSpec:
    """Parse the remembered range cookie; anything invalid means the default."""
    if not raw:
        return RangeSpec()
    try:
        return parse_range(dict(parse_qsl(raw, keep_blank_values=True)))
    except (ValueError, AttributeError):
        return RangeSpec()


def apply_range(
    result: ContractHistoryResult, spec: RangeSpec, now: float
) -> ContractHistoryResult:
    """Cut a cap-``all`` contract history result down to the range, newest first.

    Totals stay the full listing's (so the card reads "X of Y attempts");
    only the summaries are cut. Attempts without a parseable start count
    only under ``all``: they cannot be placed on the strip or in a span.
    """
    cut = apply_contract_range(tuple(result.summaries), spec, now)
    return dataclasses.replace(result, summaries=cut)


def day_strip(
    summaries: tuple[ContractAttempt, ...] | list[ContractAttempt],
    spec: RangeSpec,
    now: float,
):
    """Attempts per UTC day over the last :data:`STRIP_DAYS` days, oldest first.

    Gaps render as empty (zero-total) days so the strip always spans the same
    90 days; the selected range highlights every covered day, including empty
    ones. ``summaries`` are the full listing's; undated attempts have no day
    and never appear on the strip. Groups by outcome label (display only).
    """
    return contract_day_strip(summaries, spec, now)
