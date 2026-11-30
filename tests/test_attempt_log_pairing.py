"""Call/result pairing: FIFO per (tool, thread) over the full stream.

Vocabulary: Attempt log, Evidence file, Managed instance, Implementation
attempt.
"""

from __future__ import annotations

from agent_dashboard.attempt_log import (
    pair_tool_calls,
    paired_files,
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


def _fixture_events():
    """Parallel calls plus a missing result plus an orphan result."""
    return [
        _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
        _ev("tool_call", "Bash [main] -> 0002_tool_call.json"),
        _ev("tool_call", "Read [subagent:w1] -> 0003_tool_call.json"),
        _ev("tool_call", "Read [main] -> 0004_tool_call.json"),
        _ev("tool_result", "Bash [main] -> 0005_tool_result.json"),
        _ev("tool_result", "Bash [main] -> 0006_tool_result.json"),
        _ev("tool_result", "Read [subagent:w1] -> 0007_tool_result.json"),
        _ev("tool_result", "Write [main] -> 0008_tool_result.json"),
        _ev("model_response", "-> 0009_model_response.txt (chars=12)"),
    ]


def _parsed(events):
    """The legacy-shaped events as shared rows (pure pairing input)."""
    return tuple(read_log_event(ev, seq) for seq, ev in enumerate(events, 1))


# --- pure pairing ------------------------------------------------------------


def test_fifo_pairs_oldest_unmatched_call_first():
    events = _parsed(_fixture_events())
    assert pair_tool_calls(events) == {
        1: 5,
        5: 1,
        2: 6,
        6: 2,
        3: 7,
        7: 3,
    }


def test_parallel_calls_pair_within_their_thread():
    events = _parsed(
        [
            _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
            _ev("tool_call", "Bash [subagent:w1] -> 0002_tool_call.json"),
            _ev("tool_result", "Bash [subagent:w1] -> 0003_tool_result.json"),
            _ev("tool_result", "Bash [main] -> 0004_tool_result.json"),
        ]
    )
    assert pair_tool_calls(events) == {1: 4, 4: 1, 2: 3, 3: 2}


def test_old_calls_without_a_thread_tag_still_pair():
    events = _parsed(
        [
            _ev("tool_call", "Bash -> 0001_tool_call.json"),
            _ev("tool_result", "Bash -> 0002_tool_result.json"),
        ]
    )
    assert pair_tool_calls(events) == {1: 2, 2: 1}


def test_unpaired_rows_stay_out_of_the_map():
    events = _parsed(_fixture_events())
    pairs = pair_tool_calls(events)
    # seq 4 is a call without a result; seq 8 is a result without a
    # call; seq 9 is a model response and never pairs.
    assert 4 not in pairs
    assert 8 not in pairs
    assert 9 not in pairs
    assert paired_files(events, pairs) == {
        1: "0005_tool_result.json",
        5: "0001_tool_call.json",
        2: "0006_tool_result.json",
        6: "0002_tool_call.json",
        3: "0007_tool_result.json",
        7: "0003_tool_call.json",
    }


def test_rows_without_evidence_never_pair():
    events = _parsed(
        [
            _ev("tool_call", 'Bash [main] {"command": "ls"}'),
            _ev("tool_result", "Bash [main] -> 0002_tool_result.json"),
            _ev("skill_call", "Bash [main] -> 0003_tool_call.json"),
        ]
    )
    assert pair_tool_calls(events) == {}


def test_pairing_never_raises_on_garbage():
    assert pair_tool_calls(()) == {}
    assert pair_tool_calls(None) == {}  # type: ignore[arg-type]
    assert paired_files((), {}) == {}


# The legacy Attempt-log page (``/instances/work/attempts/98/...``) was
# retired with the legacy path (ADR 0018): pairing is covered above as pure
# input to the contract Activity/Attempt views, and the contract Attempt
# pages are pinned by the contract suites.
