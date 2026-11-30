"""Attempt log filters: level/event/q narrow the timeline, then paging applies.

Vocabulary: Attempt log, Evidence file, Managed instance, Implementation
attempt.
"""

from __future__ import annotations

from agent_dashboard.attempt_log import (
    event_names,
    filter_events,
    level_options,
    read_log_event,
)


def _ev(name, detail="", level="INFO", timestamp="2026-09-27T16:34:00Z"):
    return {
        "timestamp": timestamp,
        "level": level,
        "event": name,
        "issue_number": 98,
        "phase": "model_execution",
        "detail": detail,
    }


def _events():
    return (
        _ev("tool_call", "Bash [main] -> 0001_tool_call.json", "INFO"),
        _ev("tool_result", "Bash [main] -> 0002_tool_result.json", "INFO"),
        _ev("model_response", "reply text about widgets", "INFO"),
        _ev("token_budget_reconciled", '{"budget_tokens": 9}', "WARNING"),
        _ev("profile_loaded", "profile=default", "DEBUG"),
        _ev("tool_call", "Read [main] -> 0005_tool_call.json", "ERROR"),
    )


def _parsed(events):
    """The legacy-shaped events as shared rows (pure filter input)."""
    return tuple(read_log_event(ev, seq) for seq, ev in enumerate(events, 1))


# --- pure filter helper ------------------------------------------------------


def test_level_filter_alone():
    events = _parsed(_events())
    rows = filter_events(events, level="INFO")
    assert [ev.seq for ev in rows] == [1, 2, 3]
    assert filter_events(events, level="error")[0].seq == 6


def test_event_filter_alone():
    events = _parsed(_events())
    rows = filter_events(events, event="tool_call")
    assert [ev.seq for ev in rows] == [1, 6]


def test_q_filter_is_case_insensitive_substring_of_detail():
    events = _parsed(_events())
    assert [ev.seq for ev in filter_events(events, q="bash")] == [1, 2]
    assert [ev.seq for ev in filter_events(events, q="WIDGET")] == [3]
    assert [ev.seq for ev in filter_events(events, q="0005_tool")] == [6]


def test_filters_compose():
    events = _parsed(_events())
    rows = filter_events(events, level="INFO", event="tool_call", q="bash")
    assert [ev.seq for ev in rows] == [1]
    assert filter_events(events, level="INFO", event="tool_call") == tuple(
        [events[0]]
    )


def test_blank_filters_match_everything():
    events = _parsed(_events())
    assert filter_events(events) == events
    assert filter_events(events, level="", event="all", q="   ") == events
    assert filter_events(events, level="ALL", q=None) == events


def test_q_all_is_a_literal_substring_not_a_reset():
    events = _parsed(_events())
    rows = filter_events(events, q="all")
    # Only details containing "all" (the two tool_call rows) match;
    # the query must not read as "no filtering".
    assert rows != events
    assert [ev.seq for ev in rows] == [1, 6]


def test_unknown_filter_values_show_empty_not_error():
    events = _parsed(_events())
    assert filter_events(events, level="VERBOSE") == ()
    assert filter_events(events, event="no_such_event") == ()
    assert filter_events(events, q="zzz-no-match") == ()
    # Garbage types never raise either.
    assert filter_events(events, level=None, event=5, q=["x"]) == events


def test_filtered_rows_keep_file_line_numbers():
    events = _parsed(_events())
    rows = filter_events(events, event="tool_call")
    assert [ev.seq for ev in rows] == [1, 6]


def test_event_names_lists_names_observed_in_stream():
    events = _parsed(_events())
    assert event_names(events) == (
        "model_response",
        "profile_loaded",
        "token_budget_reconciled",
        "tool_call",
        "tool_result",
    )


def test_level_options_offer_known_levels_plus_observed_extras():
    events = _parsed(_events())
    options = level_options(events)
    assert options[:4] == ("", "INFO", "WARNING", "ERROR")
    assert "DEBUG" in options


# The legacy Attempt-log page (``/instances/work/attempts/98/...``) was
# retired with the legacy path (ADR 0018): filtering is covered above as
# pure input to the contract Attempt views, and the contract Attempt pages
# are pinned by the contract suites.
