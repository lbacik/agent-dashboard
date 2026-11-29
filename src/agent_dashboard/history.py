"""Shared display formatting for attempt figures (ADR 0018).

The legacy ``/data/logs`` history readers (the in-container collector,
the stopped-instance tree copy, the summary view models) are retired
with the legacy data path. What remains are the pure formatting helpers
the contract views read: durations for the contract history rows and
costs for the contract Attempt header.
"""

from __future__ import annotations


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as ``45s``, ``28m 32s``, ``2h 02m`` or ``1d 1h``."""
    total = int(round(seconds))
    if total < 0:
        total = 0
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def format_cost(value: int | float) -> str:
    """Format a USD cost: cents for ordinary amounts, four decimals for dust."""
    amount = float(value)
    if abs(amount) < 0.01 and amount != 0:
        return f"${amount:,.4f}"
    return f"${amount:,.2f}"
