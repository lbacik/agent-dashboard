"""One-line cockpit module bar summaries (issue #235).

Every numbered cockpit module carries a live one-line summary in its bar,
next to the label, in the shared ``.vc-module-sum`` style. The operator can
collapse most of the cockpit and still see what matters. The summary shows
only while its module is collapsed (CSS hides it in an open module, no JS).

All text is computed here, in framework-free view-model code; templates only
render the resulting strings (AGENTS.md). The legacy and contract paths share
these builders, so the same state renders the same summary on both paths
(ADR 0017). Unknown, stale, unavailable and genuinely-empty states are spelled
out in words, never as a colour and never as an old value shown as current.

Per-module contracts (also in DESIGN.md, Instance cockpit):

- 01 Control console: ``Controls unavailable: <reason>`` when unavailable,
  else the existing timeline-summary wording (including ``0 commands``);
  stale telemetry appends ``stale``.
- 02 Identity & last attempt: ``needs operator · `` first when set, then
  ``<instance-state> · <intake> · last <last>``; ``last none`` only when
  known absent, ``unknown`` for missing parts, stale parts gain ``(stale)``.
- 03 Activity: the existing in-progress wording and the ``unavailable``
  fallback; known idle reads ``no attempt in progress``.
- 04 Current attempt: ``#<issue> · budget <pct> · ctx <pct>`` with ``soft
  crossed``, ``hot``, ``estimated`` and ``stale`` in words where applicable;
  ``unknown`` for unknown inputs, ``none`` only for a known-absent attempt.
- 05 Attempt statistics: ``<range> · <N> attempts`` plus nonzero outcome
  counts in the body's stable order/labels, with unreadable/capped
  qualifications where applicable; zero is valid only for a successfully
  read empty range, otherwise ``unavailable`` with the reason.
- 06 Recent events: the newest displayed event as ``<HH:MM> <level> <name>``
  plus ``#<issue>`` when present; missing fields read ``unknown``,
  a known-empty list reads ``no recent events``, stale appends ``stale``.
- Unsupported-schema variant: ``unavailable: unsupported schema v<N>``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: Initial text of the asynchronously loaded bar slots (control, activity,
#: statistics): the body/commands or stats response replaces it out of band.
LOADING_TEXT = "loading"

#: Idle text for module 03 (both paths) and empty legacy Activity streams.
NO_ATTEMPT_TEXT = "no attempt in progress"

#: Markers the legacy view models use for missing values; the identity and
#: events summaries normalise these to ``unknown`` per the 02/06 contracts.
_MISSING_MARKERS = frozenset({"", "unavailable", "n/a", "—"})


def _known(text: Any) -> str | None:
    """A display string, or None when it is missing (None/blank/a marker)."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped or stripped in _MISSING_MARKERS:
        return None
    return stripped


def _pct(value: Any) -> str:
    """A percentage for the 04 summary: ``"32.8%"``, or ``"unknown"``."""
    if isinstance(value, bool):
        return "unknown"
    if not isinstance(value, (int, float)):
        return "unknown"
    return f"{value:g}%"


def _hhmm(short_time: Any) -> str:
    """An ``HH:MM`` clock reading for the 06 summary, else ``"unknown"``."""
    if not isinstance(short_time, str):
        return "unknown"
    clock = short_time.strip()
    if (
        len(clock) == 8
        and clock[2] == ":"
        and clock[5] == ":"
        and clock.replace(":", "").isdigit()
    ):
        return clock[:5]
    if (
        len(clock) == 5
        and clock[2] == ":"
        and clock.replace(":", "").isdigit()
    ):
        return clock
    return "unknown"


# --- 01 Control console ------------------------------------------------------


def control_console_summary(
    *,
    unavailable: str | None,
    stale: bool = False,
    commands_summary: str = "0 commands",
) -> str:
    """The 01 bar summary from the console view model and timeline text."""
    if isinstance(unavailable, str) and unavailable.strip():
        return f"Controls unavailable: {unavailable.strip()}"
    text = commands_summary.strip() if isinstance(commands_summary, str) else ""
    if not text:
        text = "0 commands"
    if stale:
        text += " · stale"
    return text


# --- 02 Identity & last attempt ----------------------------------------------


def identity_summary(
    *,
    needs_operator: bool = False,
    state: Any = None,
    state_stale: bool = False,
    intake: Any = None,
    intake_stale: bool = False,
    last_issue: Any = None,
    last_outcome: Any = None,
    last_state: str = "unknown",  # "present" | "absent" | "unknown"
) -> str:
    """The 02 bar summary from normalised identity parts (both paths)."""
    bits: list[str] = []
    if needs_operator:
        bits.append("needs operator")
    state_text = _known(state) or "unknown"
    if state_stale and state_text != "unknown":
        state_text += " (stale)"
    intake_text = _known(intake) or "unknown"
    if intake_stale and intake_text != "unknown":
        intake_text += " (stale)"
    bits.extend((state_text, intake_text))
    if last_state == "absent":
        bits.append("last none")
    elif last_state == "present":
        outcome = _known(last_outcome) or "unknown"
        raw_issue = last_issue
        is_issue = isinstance(raw_issue, int) and not isinstance(raw_issue, bool)
        issue = raw_issue if is_issue else None
        if issue is not None:
            bits.append(f"last #{issue} {outcome}")
        elif _known(last_outcome) is not None:
            bits.append(f"last {outcome}")
        else:
            bits.append("last unknown")
    else:
        bits.append("last unknown")
    return " · ".join(bits)


def legacy_identity_summary(drawer: Any, *, state: Any) -> str:
    """The 02 bar summary for a legacy snapshot's drawer view model."""
    if drawer is None or not getattr(drawer, "has_snapshot", False):
        return identity_summary(state=None, last_state="unknown")
    last_present = bool(getattr(drawer, "last_present", False))
    return identity_summary(
        needs_operator=bool(getattr(drawer, "recovery_present", False)),
        state=state,
        state_stale=False,
        intake=getattr(drawer, "intake", None),
        intake_stale=bool(getattr(drawer, "intake_stale", False)),
        last_issue=getattr(drawer, "last_issue", None),
        last_outcome=getattr(drawer, "last_outcome", None),
        last_state="present" if last_present else "absent",
    )


def contract_identity_summary(detail: Any) -> str:
    """The 02 bar summary for a contract Status Snapshot view model."""
    if detail is None or not getattr(detail, "has_snapshot", False):
        return identity_summary(state=None, last_state="unknown")
    instance_observed = getattr(detail, "instance_observed", None)
    intake_observed = getattr(detail, "intake_observed", None)
    last = getattr(detail, "last_finished", None)
    try:
        from .contract_status import needs_operator as _needs_operator

        flagged = bool(_needs_operator(detail))
    except Exception:
        flagged = bool(getattr(detail, "last_finished_attention", False))
    return identity_summary(
        needs_operator=flagged,
        state=getattr(detail, "instance_state", None),
        state_stale=bool(getattr(instance_observed, "stale", False)),
        intake=getattr(detail, "intake_state", None),
        intake_stale=bool(getattr(intake_observed, "stale", False)),
        last_issue=getattr(last, "issue_number", None) if last is not None else None,
        last_outcome=getattr(last, "outcome_label", None) if last is not None else None,
        last_state="present" if last is not None else "absent",
    )


# --- 03 Activity -------------------------------------------------------------


@dataclass(frozen=True)
class ActivitySummary:
    """The 03 bar summary: a bold lead plus plain rest, or plain text.

    The tool/step variants emphasise the tool or step name (``lead`` in
    bold, ``rest`` plain); every other variant renders ``text`` plainly.
    Framework-free: strings only, no markup.
    """

    lead: str | None = None
    rest: str = ""
    text: str = ""


def _activity_text(summary: ActivitySummary) -> str:
    if summary.lead:
        return f"{summary.lead} {summary.rest}".strip() if summary.rest else summary.lead
    return summary.text


def legacy_activity_summary(
    activity: Any,
    *,
    cur_elapsed: str = "",
    since_elapsed: str = "",
    step_label: str = "",
    error: str | None = None,
) -> ActivitySummary:
    """The 03 bar summary from a legacy Activity widget state.

    Mirrors the widget's in-progress wording with the same ``unavailable``
    fallback; an empty stream reads as known idle (``no attempt in
    progress``), like the contract path and the drawer placeholder.
    """
    if error:
        return ActivitySummary(text="unavailable")
    state = getattr(activity, "state", None)
    if state == "tool":
        current = getattr(activity, "current", ()) or ()
        tool = getattr(getattr(current[-1], "evidence", None), "tool", None) if current else None
        rest = f"running {cur_elapsed.strip()}" if cur_elapsed.strip() else "running"
        return ActivitySummary(lead=str(tool) if tool else None, rest=rest, text=rest)
    if state == "step":
        rest = f"· {since_elapsed.strip()}" if since_elapsed.strip() else ""
        label = step_label.strip()
        return ActivitySummary(lead=label or None, rest=rest, text=f"{label} {rest}".strip())
    if state == "model":
        age = since_elapsed.strip()
        text = f"model working · {age}" if age else "model working"
        last_call = getattr(activity, "last_call", None)
        tool = getattr(getattr(last_call, "evidence", None), "tool", None)
        if tool:
            text += f" · last: {tool}"
        return ActivitySummary(text=text)
    return ActivitySummary(text=NO_ATTEMPT_TEXT)


def contract_activity_summary(
    *,
    error: str | None,
    current: Any = None,
    last_activity_age: str | None = None,
) -> ActivitySummary:
    """The 03 bar summary from a contract current attempt (or its absence)."""
    if error:
        return ActivitySummary(text="unavailable")
    if current is None:
        return ActivitySummary(text=NO_ATTEMPT_TEXT)
    phase = getattr(current, "native_phase", None)
    lead = str(phase) if isinstance(phase, str) and phase else None
    age = last_activity_age.strip() if isinstance(last_activity_age, str) else ""
    rest = f"· last activity {age}" if age else ""
    text = f"{lead} {rest}".strip() if lead else "no attempt in progress"
    return ActivitySummary(lead=lead, rest=rest, text=text)


# --- 04 Current attempt ------------------------------------------------------


def current_summary(
    *,
    issue: Any = None,
    budget_pct: Any = None,
    ctx_pct: Any = None,
    soft_crossed: bool = False,
    hot: bool = False,
    estimated: bool = False,
    stale: bool = False,
    presence: str = "unknown",  # "present" | "absent" | "unknown"
) -> str:
    """The 04 bar summary from normalised attempt parts (both paths)."""
    if presence == "absent":
        return "none"
    if presence != "present":
        return "unknown"
    head = f"#{issue}" if isinstance(issue, int) and not isinstance(issue, bool) else "unknown"
    bits = [head, f"budget {_pct(budget_pct)}", f"ctx {_pct(ctx_pct)}"]
    if soft_crossed:
        bits.append("soft crossed")
    if hot:
        bits.append("hot")
    if estimated:
        bits.append("estimated")
    if stale:
        bits.append("stale")
    return " · ".join(bits)


def legacy_current_summary(drawer: Any, *, stale: bool = False) -> str:
    """The 04 bar summary for a legacy snapshot's drawer view model."""
    if drawer is None or not getattr(drawer, "has_snapshot", False):
        return current_summary(presence="unknown")
    state = getattr(drawer, "current_state", "missing")
    if state == "na":
        return current_summary(presence="absent")
    if state != "active":
        return current_summary(presence="unknown")
    return current_summary(
        issue=getattr(drawer, "issue_number", None),
        budget_pct=getattr(drawer, "budget_used_pct", None),
        ctx_pct=getattr(drawer, "context_used_pct", None),
        soft_crossed=bool(getattr(drawer, "soft_crossed", False)),
        hot=bool(getattr(drawer, "context_hot", False)),
        estimated=bool(getattr(drawer, "budget_hatched", False))
        or bool(getattr(drawer, "context_hatched", False)),
        stale=stale,
        presence="present",
    )


def contract_current_summary(detail: Any) -> str:
    """The 04 bar summary for a contract Status Snapshot view model."""
    if detail is None or not getattr(detail, "has_snapshot", False):
        return current_summary(presence="unknown")
    current = getattr(detail, "current", None)
    if current is None:
        return current_summary(presence="absent")
    gauge = getattr(current, "gauge", None)
    freshness = getattr(current, "freshness", None)
    return current_summary(
        issue=getattr(current, "issue_number", None),
        budget_pct=getattr(gauge, "budget_used_pct", None),
        ctx_pct=getattr(gauge, "context_used_pct", None),
        soft_crossed=getattr(gauge, "soft_crossed", None) is True,
        hot=bool(getattr(gauge, "context_hot", False)),
        estimated=bool(getattr(gauge, "budget_hatched", False))
        or bool(getattr(gauge, "context_hatched", False)),
        stale=bool(getattr(freshness, "stale", False)),
        presence="present",
    )


# --- 05 Attempt statistics ---------------------------------------------------


def stats_summary(
    *,
    range_label: str,
    error: str | None = None,
    shown: int = 0,
    counts: Sequence[tuple[str, int]] = (),
    unreadable: int = 0,
    capped: bool = False,
    cap: Any = None,
) -> str:
    """The 05 bar summary for one range cut (both paths).

    ``counts`` are ``(label, count)`` pairs in the body's stable
    outcome order; only nonzero counts render. ``shown`` of zero is valid
    only for a successfully read empty range, otherwise ``unavailable``
    with the reason.
    """
    if isinstance(error, str) and error.strip():
        return f"unavailable: {error.strip()}"
    raw_label = range_label.strip() if isinstance(range_label, str) else ""
    label = raw_label if raw_label else "unknown range"
    noun = "attempt" if shown == 1 else "attempts"
    bits = [f"{label} · {shown} {noun}"]
    for name, count in counts:
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            bits.append(f"{name} {count}")
    if isinstance(unreadable, int) and not isinstance(unreadable, bool) and unreadable > 0:
        bits.append(f"{unreadable} unreadable")
    if capped and isinstance(cap, int) and not isinstance(cap, bool):
        bits.append(f"capped at {cap}")
    return " · ".join(bits)


# --- 06 Recent events --------------------------------------------------------


def events_summary(
    *,
    short_time: Any = None,
    level: Any = None,
    name: Any = None,
    issue: Any = None,
    state: str = "unknown",  # "present" | "absent" | "unknown"
    stale: bool = False,
) -> str:
    """The 06 bar summary for the newest displayed event (both paths)."""
    if state == "absent":
        return "no recent events"
    if state != "present":
        return "unknown"
    level_text = _known(level) or "unknown"
    name_text = _known(name) or "unknown"
    base = f"{_hhmm(short_time)} {level_text} {name_text}"
    if isinstance(issue, int) and not isinstance(issue, bool):
        base += f" #{issue}"
    if stale:
        base += " · stale"
    return base


def legacy_events_summary(drawer: Any, *, stale: bool = False) -> str:
    """The 06 bar summary for a legacy snapshot's drawer view model."""
    if drawer is None or not getattr(drawer, "has_snapshot", False):
        return events_summary(state="unknown")
    events = getattr(drawer, "events", ()) or ()
    if not events:
        return events_summary(state="absent")
    newest = events[0]
    return events_summary(
        short_time=getattr(newest, "short_time", None),
        level=getattr(newest, "level", None),
        name=getattr(newest, "name", None),
        state="present",
        stale=stale,
    )


def contract_events_summary(detail: Any, *, stale: bool = False) -> str:
    """The 06 bar summary for a contract Status Snapshot view model."""
    if detail is None or not getattr(detail, "has_snapshot", False):
        return events_summary(state="unknown")
    events = getattr(detail, "events", ()) or ()
    if not events:
        return events_summary(state="absent")
    newest = events[0]
    return events_summary(
        short_time=getattr(newest, "short_time", None),
        level=getattr(newest, "level", None),
        name=getattr(newest, "event", None),
        issue=getattr(newest, "issue", None),
        state="present",
        stale=stale,
    )


# --- Unsupported-schema variant ----------------------------------------------


def unsupported_schema_summary(version: Any) -> str:
    """The bar summary for every module of the unsupported-schema variant."""
    return f"unavailable: unsupported schema v{version}"
