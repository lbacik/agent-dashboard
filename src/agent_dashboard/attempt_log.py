"""Attempt event rows: the shared event stream view models (ADR 0018).

The legacy Attempt log page and its gateway readers are retired. What
remains is the pure event machinery the contract Activity and Attempt
code reads: one ordered :class:`LogEvent` row per stream line (never
raising: garbage becomes a synthetic row), Evidence reference parsing
with the read allow-list, stream filtering and pairing, paging, and the
Evidence preview formatting. Contract readers (:mod:`contract_activity`,
:mod:`contract_attempt`) map archive members onto these rows, so the
Activity derivation and previews apply unchanged.

Tolerance rules:

- an unparsable stream line becomes a synthetic ``unparsable_line``
  WARNING row, so row numbers keep matching the file;
- unknown event names render generically (name plus detail text);
  unknown levels render unstyled (``level_known`` is False);
- unknown fields are ignored; no function raises on garbage input.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

#: Rows per page on the Attempt log page.
LOG_PAGE_SIZE = 200

#: Levels the agent writes; anything else renders unstyled.
KNOWN_LEVELS = ("INFO", "WARNING", "ERROR")

#: Header notice when the attempt summary file is missing.
NO_ATTEMPT_JSON = "no attempt.json: in progress or crashed"

#: Evidence files an event detail may name: numbered tool call, tool
#: result and model response files. A detail whose file fails this
#: allow-list never becomes a link.
EVIDENCE_FILE_RE = re.compile(
    r"\d{4,}_(tool_call\.json|tool_result\.json|model_response\.txt)\Z"
)


def validate_log_file(filename: str) -> str:
    """Return the file name when it is on the read allow-list, else raise.

    Only numbered Evidence files pass; anything else (``..``, command
    logs, transcripts) is rejected before any read. Never raises on
    garbage input beyond the :class:`ValueError`.
    """
    if isinstance(filename, str) and filename and EVIDENCE_FILE_RE.fullmatch(filename):
        return filename
    raise ValueError(f"invalid log file: {filename!r}")


#: Events whose detail may name an Evidence file. Skill events carry their
#: payload inline, have no file, and stay plain rows.
EVIDENCE_EVENTS = ("tool_call", "tool_result", "model_response")

#: Evidence reference in an event detail: the tool name, the optional
#: ``[main]``/``[subagent:id]`` thread tag (absent on old agent versions),
#: and the numbered Evidence file. The detail may carry a suffix after the
#: file name (e.g. `` (chars=85)`` on model responses). Model responses
#: carry no tool name at all (``-> <file> (chars=<N>)`` per the layout
#: research), so a bare ``->`` prefix links those too.
EVIDENCE_REF_RE = re.compile(
    r"^(?:(?P<tool>.*?)(?: \[(?P<thread>main|subagent:[^\]]+)\])? -> |-> )"
    r"(?P<file>\d{4,}_(?:tool_call\.json|tool_result\.json|model_response\.txt))"
)


@dataclass(frozen=True)
class EvidenceRef:
    """One Evidence reference parsed from an event detail: tool name, the
    optional thread tag, and the allow-listed file name."""

    tool: str
    thread: str | None
    file: str


def parse_evidence_ref(event: Any, detail: Any) -> EvidenceRef | None:
    """Parse an Evidence reference from one event detail, or ``None``.

    Only ``tool_call``, ``tool_result`` and ``model_response`` events link
    to a file. A detail without ``->`` stays a plain row, and a file name
    that fails the read allow-list never becomes a link. Never raises.
    """
    try:
        if event not in EVIDENCE_EVENTS or not isinstance(detail, str):
            return None
        match = EVIDENCE_REF_RE.match(detail)
        if match is None:
            return None
        candidate = detail[match.start("file") :].split()[0]
        if candidate != match.group("file"):
            return None
        validate_log_file(candidate)
    except (ValueError, IndexError):
        return None
    return EvidenceRef(
        tool=match.group("tool") or "",
        thread=match.group("thread"),
        file=candidate,
    )


@dataclass(frozen=True)
class LogEvent:
    """One ordered event row: ``seq`` is the 1-based line number in the file."""

    seq: int
    timestamp_text: str = ""
    time_text: str = ""
    level: str = ""
    level_known: bool = False
    event: str = "unknown"
    detail: str = ""
    evidence: EvidenceRef | None = None


def _str(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def _hms(raw: Any) -> str:
    """``HH:MM:SS`` of an event timestamp, or ``""`` when unknown."""
    if not isinstance(raw, str) or len(raw) < 19:
        return ""
    return raw[11:19]


def _read_event(entry: Any, seq: int) -> LogEvent:
    """One ordered row; never raises: garbage becomes a synthetic row."""
    if not isinstance(entry, dict):
        text = entry if isinstance(entry, str) else ""
        return LogEvent(
            seq=seq,
            level="WARNING",
            level_known=True,
            event="unparsable_line",
            detail=text[:200],
        )
    timestamp = entry.get("timestamp")
    timestamp_text = timestamp if isinstance(timestamp, str) and timestamp else ""
    level_raw = entry.get("level")
    level = level_raw if isinstance(level_raw, str) and level_raw else ""
    name = entry.get("event")
    event = name if isinstance(name, str) and name else "unknown"
    detail_raw = entry.get("detail")
    if isinstance(detail_raw, str):
        detail = detail_raw
    elif detail_raw is None:
        detail = ""
    else:
        try:
            detail = str(detail_raw)
        except Exception:
            detail = ""
    return LogEvent(
        seq=seq,
        timestamp_text=timestamp_text,
        time_text=_hms(timestamp),
        level=level,
        level_known=level in KNOWN_LEVELS,
        event=event,
        detail=detail,
        evidence=parse_evidence_ref(event, detail),
    )


def read_log_event(entry: Any, seq: int) -> LogEvent:
    """One ordered row from a decoded event entry (public for other readers).

    ``entry`` carries ``timestamp``, ``level``, ``event`` and ``detail``
    like an Attempt log line; never raises (see :func:`_read_event`).
    """
    return _read_event(entry, seq)


def _text(value: Any) -> str:
    """Filter input as text; garbage (None, numbers, lists) reads as blank."""
    return value if isinstance(value, str) else ""


def _active(value: Any) -> str:
    """One stripped filter value; blank or ``all`` means no filtering."""
    text = _text(value).strip()
    return "" if text.lower() == "all" else text


def event_names(events: tuple[LogEvent, ...]) -> tuple[str, ...]:
    """Event names observed in this stream, sorted for a stable select."""
    return tuple(sorted({ev.event for ev in events if ev.event}))


def level_options(events: tuple[LogEvent, ...]) -> tuple[str, ...]:
    """Level select options: blank (All) first, then known levels, then extras.

    Known levels stay selectable even when the stream has no such row (the
    result is then simply empty); levels the agent wrote outside
    :data:`KNOWN_LEVELS` (e.g. ``DEBUG``) are appended sorted so they can
    still be picked.
    """
    extras = sorted(
        {ev.level for ev in events if ev.level and ev.level not in KNOWN_LEVELS}
    )
    return ("", *KNOWN_LEVELS, *extras)


def filter_events(
    events: tuple[LogEvent, ...],
    level: Any = "",
    event: Any = "",
    q: Any = "",
) -> tuple[LogEvent, ...]:
    """Narrow the full stream before paging; never raises on garbage input.

    ``level`` matches exactly (case-insensitively), ``event`` matches
    exactly, ``q`` is a case-insensitive substring of the detail. Blank
    (or ``all`` for the two selects) means no filtering for that field;
    unknown values simply match nothing, so the page renders an empty
    result. ``q`` keeps a literal ``all``: only a blank query matches
    everything. Rows keep their file line numbers (``seq``), never
    positions in the filtered list.
    """
    wanted_level = _active(level)
    wanted_event = _active(event)
    needle = _text(q).strip().lower()

    def _keep(ev: LogEvent) -> bool:
        if wanted_level and ev.level.upper() != wanted_level.upper():
            return False
        if wanted_event and ev.event != wanted_event:
            return False
        return not needle or needle in ev.detail.lower()

    return tuple(ev for ev in events if _keep(ev))


def pair_tool_calls(events: tuple[LogEvent, ...]) -> dict[int, int]:
    """FIFO pair tool calls with their results, both directions.

    Results carry no call id, so a ``tool_result`` takes the oldest
    unmatched ``tool_call`` with the same ``(tool, thread)`` key in event
    order, as the prototype does. Runs over the full stream before
    filtering and paging, so a pair link works across pages and filters.
    Calls without a result, and results without a call, stay unpaired.
    Model responses never pair. Never raises.
    """
    try:
        rows = tuple(events)
    except TypeError:
        return {}
    pending: dict[tuple[str, str | None], deque[int]] = defaultdict(deque)
    by_seq: dict[int, LogEvent] = {}
    for ev in rows:
        if isinstance(ev, LogEvent):
            by_seq.setdefault(ev.seq, ev)
    pairs: dict[int, int] = {}
    for ev in rows:
        if not isinstance(ev, LogEvent) or ev.evidence is None:
            continue
        try:
            key = (ev.evidence.tool, ev.evidence.thread)
            if ev.event == "tool_call":
                pending[key].append(ev.seq)
            elif ev.event == "tool_result" and pending[key]:
                call_seq = pending[key].popleft()
                pairs[call_seq] = ev.seq
                pairs[ev.seq] = call_seq
        except (AttributeError, TypeError):
            continue
    # Drop pairs whose counterpart lost its evidence (defensive: the map
    # above only pairs evidence rows, but callers may pass stale seqs).
    return {
        seq: other for seq, other in pairs.items() if other in by_seq and seq in by_seq
    }


def paired_files(
    events: tuple[LogEvent, ...], pairs: dict[int, int] | None = None
) -> dict[int, str]:
    """Map each paired row ``seq`` to its counterpart's Evidence file name.

    Computed from the full stream (see :func:`pair_tool_calls`); rows
    without a pair, or whose counterpart has no Evidence file, are absent.
    Never raises.
    """
    try:
        rows = tuple(events)
    except TypeError:
        return {}
    try:
        pair_map = dict(pairs) if pairs is not None else pair_tool_calls(rows)
    except (TypeError, ValueError):
        return {}
    by_seq: dict[int, LogEvent] = {}
    for ev in rows:
        if isinstance(ev, LogEvent):
            by_seq.setdefault(ev.seq, ev)
    out: dict[int, str] = {}
    for seq, other in pair_map.items():
        counterpart = by_seq.get(other)
        if (
            counterpart is not None
            and counterpart.evidence is not None
            and counterpart.evidence.file
        ):
            out[seq] = counterpart.evidence.file
    return out


def parse_page(raw: Any, pages: int) -> int:
    """Clamp a ``?page=`` value into ``1..pages``; garbage means page 1."""
    try:
        number = int(str(raw).strip())
    except (ValueError, TypeError, AttributeError):
        return 1
    return min(max(number, 1), max(pages, 1))


def paginate(
    events: tuple[LogEvent, ...], page: Any, *, per_page: int = LOG_PAGE_SIZE
) -> tuple[tuple[LogEvent, ...], int, int]:
    """Slice the ordered stream into one page: ``(rows, page, pages)``."""
    pages = max(1, -(-len(events) // per_page))
    number = parse_page(page, pages)
    start = (number - 1) * per_page
    return events[start : start + per_page], number, pages


def format_file_mb(size_bytes: int) -> str:
    """``M B`` display for the truncation notice, e.g. ``4.2 MB``."""
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def format_preview(filename: str, content: bytes, truncated: bool) -> str:
    """Display text for one Evidence file fragment: decoded as read.

    Formatted means pretty-printed JSON for ``*.json``; it falls back to the
    raw text when the content is truncated or is not valid JSON. ``raw=1``
    callers pass the result through unchanged by rendering without calling
    this function. Never raises on garbage input.
    """
    try:
        text = content.decode("utf-8", errors="replace")
    except Exception:
        return ""
    if truncated or not filename.endswith(".json"):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    try:
        return json.dumps(parsed, indent=2)
    except (ValueError, TypeError):
        return text
