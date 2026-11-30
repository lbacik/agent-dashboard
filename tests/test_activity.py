"""Contract Activity widget: Now and Last-call panes from the Attempt Archive.

The drawer's Activity widget shows the same panes for every instance (ADR
0017): the tool call running now (or the model working), and the latest
paired call with its response. A contract instance reads them from its
Attempt Archive: ``events.jsonl`` maps onto the shared event rows (so
:mod:`agent_dashboard.activity` pairing and previews apply unchanged),
and the Evidence files it names arrive in one more export exec. A backend
whose events name no Evidence (coding-agent's shape) reads its model turns
from ``transcript.jsonl`` instead, Evidence included. The scroll keeper
keys travel with the same markup: the body keeps the stable
``activity-body`` key while each call/response pane keys per call.
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from fake_gateway import FakeGateway
from fastapi.testclient import TestClient

from agent_dashboard.activity import (
    call_preview,
    elapsed_text,
    find_activity,
    result_preview,
    step_label,
    turn_pairs,
)
from agent_dashboard.app import create_app
from agent_dashboard.attempt_log import read_log_event
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import Settings
from agent_dashboard.contract_actions import ActionMember, TimelineAction
from agent_dashboard.contract_activity import (
    ActionModeCache,
    fetch_members,
    find_manifest_activity,
    read_archive_events,
)
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    ControlExec,
    ManagedInstance,
)

ATTEMPT_ID = "#42/1"


def _ev(name, detail="", level="INFO", timestamp="2026-09-27T16:34:00Z"):
    return {
        "timestamp": timestamp,
        "level": level,
        "event": name,
        "issue_number": 98,
        "phase": "model_execution",
        "detail": detail,
    }


def _parsed(events):
    """The legacy-shaped events as shared rows (pure pairing/preview input)."""
    return tuple(read_log_event(ev, seq) for seq, ev in enumerate(events, 1))


def _cline(event, text, at="2026-11-06T09:00:00Z", level="info"):
    """One ``events.jsonl`` line in the simple-coding-agent native shape."""
    return {"at": at, "level": level, "event": event, "text": text}


def _tool_lines():
    """A running Read call plus a paired Bash last call, archive-shaped."""
    return [
        _cline(
            "native.tool_call",
            "Bash [main] -> 0001_tool_call.json",
            at="2026-11-06T09:00:00Z",
        ),
        _cline(
            "native.tool_result",
            "Bash [main] -> 0002_tool_result.json",
            at="2026-11-06T09:00:09Z",
        ),
        _cline(
            "native.model_response",
            "-> 0003_model_response.txt (chars=3)",
            at="2026-11-06T09:01:00Z",
        ),
        _cline(
            "native.tool_call",
            "Read [main] -> 0004_tool_call.json",
            at="2026-11-06T09:02:00Z",
        ),
    ]


def _tool_files():
    return {
        "0001_tool_call.json": json.dumps(
            {"command": "ls -la", "description": "list files"}
        ).encode(),
        "0002_tool_result.json": json.dumps(
            {"stdout": "a\n", "stderr": "", "is_error": False}
        ).encode(),
        "0003_model_response.txt": b"working on the widget",
        "0004_tool_call.json": json.dumps({"file_path": "/x.py"}).encode(),
    }


def _status_result():
    """The pinned package ``status-active`` result (current attempt #42/1)."""
    from agent_operator_contract import documents

    return json.loads(documents.load_fixture("status-active")["stdout"])["result"]


def make_activity_client(event_lines, files=None):
    """A running contract instance with a scripted Attempt Archive."""
    now = time.time()
    state = FleetState()
    gateway = FakeGateway(
        [
            ManagedInstance(
                "work",
                "abc123",
                "running",
                path=CONTRACT_PATH,
                instance="work",
                exec_user="agent",
                backend="coding-agent",
            )
        ]
    )
    gateway.set_contract_snapshot("abc123", _status_result())
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    members = {
        "events.jsonl": "\n".join(json.dumps(line) for line in event_lines).encode()
    }
    members.update(files or {})
    gateway.set_contract_archive("abc123", ATTEMPT_ID, members)
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), state, gateway


BASH_CALL = json.dumps({"command": "ls -la", "description": "list files"}).encode()
BASH_RESULT = json.dumps(
    {"stdout": "a\n", "stderr": "", "is_error": False}
).encode()
MODEL_TXT = b"working on the widget"


# --- per-turn pairing --------------------------------------------------------


def test_abandoned_call_in_earlier_turn_never_shows_as_current():
    events = _parsed(
        [
            _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
            _ev("model_response", "-> 0002_model_response.txt (chars=3)"),
            _ev("tool_call", "Bash [main] -> 0003_tool_call.json"),
            _ev("tool_result", "Bash [main] -> 0004_tool_result.json"),
        ]
    )
    pairs = turn_pairs(events)
    assert pairs == {3: 4, 4: 3}
    activity = find_activity(events)
    assert activity.state == "model"
    assert activity.current == ()
    assert activity.last_call is not None and activity.last_call.seq == 3
    assert activity.last_result is not None and activity.last_result.seq == 4


def test_current_call_runs_after_latest_model_response():
    events = _parsed(
        [
            _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
            _ev("tool_result", "Bash [main] -> 0002_tool_result.json"),
            _ev("model_response", "-> 0003_model_response.txt (chars=3)"),
            _ev("tool_call", "Bash [main] -> 0004_tool_call.json"),
        ]
    )
    activity = find_activity(events)
    assert activity.state == "tool"
    assert [ev.seq for ev in activity.current] == [4]
    assert activity.since is not None and activity.since.seq == 4


def test_parallel_running_calls_count_beyond_the_latest():
    events = _parsed(
        [
            _ev("model_response", "-> 0001_model_response.txt (chars=3)"),
            _ev("tool_call", "Bash [main] -> 0002_tool_call.json"),
            _ev("tool_call", "Read [main] -> 0003_tool_call.json"),
        ]
    )
    activity = find_activity(events)
    assert activity.state == "tool"
    assert [ev.seq for ev in activity.current] == [2, 3]


def test_model_working_uses_last_event_and_last_message():
    events = _parsed(
        [
            _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
            _ev("tool_result", "Bash [main] -> 0002_tool_result.json"),
            _ev("model_response", "-> 0003_model_response.txt (chars=3)"),
        ]
    )
    activity = find_activity(events)
    assert activity.state == "model"
    assert activity.since is not None and activity.since.seq == 3
    assert activity.last_message is not None and activity.last_message.seq == 3


def test_step_after_model_execution_finished():
    events = _parsed(
        [
            _ev("model_execution_started", "issue_body_length=10"),
            _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
            _ev("tool_result", "Bash [main] -> 0002_tool_result.json"),
            _ev("model_response", "-> 0003_model_response.txt (chars=3)"),
            _ev("model_execution_finished", "status=succeeded; done."),
            _ev("final_check_started", "check=uv run pytest"),
        ]
    )
    activity = find_activity(events)
    assert activity.state == "step"
    assert activity.since is not None and activity.since.seq == 6
    assert step_label(activity.since) == "Final check started"
    # The last call stays; the model's last message is not "now" any more.
    assert activity.last_call is not None and activity.last_call.seq == 2
    assert activity.last_message is None


def test_step_before_model_execution_starts():
    events = _parsed(
        [
            _ev("issue_claimed", "title='x'"),
            _ev("setup_started", ""),
        ]
    )
    activity = find_activity(events)
    assert activity.state == "step"
    assert activity.since is not None and activity.since.seq == 2


def test_model_working_once_model_execution_starts():
    events = _parsed(
        [
            _ev("setup_succeeded", ""),
            _ev("model_dispatch_starting", "continuation=True"),
            _ev("model_execution_started", "issue_body_length=10"),
        ]
    )
    assert find_activity(events).state == "model"


def test_redispatch_after_a_finish_reads_as_model_working():
    events = _parsed(
        [
            _ev("model_execution_started", ""),
            _ev("model_execution_finished", "status=succeeded"),
            _ev("final_check_failed", ""),
            _ev("model_execution_started", ""),
            _ev("model_response", "-> 0001_model_response.txt (chars=3)"),
        ]
    )
    assert find_activity(events).state == "model"


def test_finish_whose_start_fell_out_of_the_tail_reads_as_a_step():
    events = _parsed(
        [
            _ev("model_response", "-> 0001_model_response.txt (chars=3)"),
            _ev("model_execution_finished", "status=succeeded"),
        ]
    )
    assert find_activity(events).state == "step"


def test_step_label_drops_the_native_prefix():
    events = _parsed([_ev("native.final_check_started", "")])
    assert step_label(events[0]) == "Final check started"


def test_activity_shows_the_agent_step_outside_the_model():
    lines = [
        _cline("model_execution_started", ""),
        _cline("native.tool_call", "Bash [main] -> 0001_tool_call.json"),
        _cline("native.tool_result", "Bash [main] -> 0002_tool_result.json"),
        _cline("native.model_response", "-> 0003_model_response.txt (chars=3)"),
        _cline("model_execution_finished", "status=succeeded"),
        _cline("final_check_started", "check=uv run pytest"),
    ]
    client, _, _ = make_activity_client(
        lines,
        {
            "0001_tool_call.json": BASH_CALL,
            "0002_tool_result.json": BASH_RESULT,
            "0003_model_response.txt": MODEL_TXT,
        },
    )
    body = client.get("/instances/work/activity").text
    assert 'class="activity-now activity-now-step"' in body
    assert "<strong>Final check started</strong>" in body
    assert "check=uv run pytest" in body
    assert "Model is working" not in body
    assert "model working" not in body
    assert "working on the widget" not in body
    assert "Last call" in body


def test_empty_stream_reads_as_empty():
    assert find_activity(()).state == "empty"
    assert turn_pairs(()) == {}


def test_turn_pairs_never_raise_on_garbage():
    assert turn_pairs(None) == {}  # type: ignore[arg-type]
    assert find_activity(None).state == "empty"  # type: ignore[arg-type]


def test_archive_events_map_native_tool_calls_onto_shared_rows():
    rows = read_archive_events(
        "\n".join(json.dumps(line) for line in _tool_lines()).encode()
    )
    assert [row.event for row in rows] == [
        "tool_call",
        "tool_result",
        "model_response",
        "tool_call",
    ]
    activity = find_activity(rows)
    assert activity.state == "tool"
    assert [ev.seq for ev in activity.current] == [4]
    assert activity.last_call is not None and activity.last_call.seq == 1
    assert activity.last_result is not None and activity.last_result.seq == 2


# --- previews ----------------------------------------------------------------


def test_bash_call_preview_shows_description_and_command():
    head, body = call_preview(
        "Bash", json.dumps({"command": "ls -la", "description": "list"}).encode()
    )
    assert head == "list"
    assert body == "ls -la"


def test_bash_result_preview_shows_stdout_then_stderr():
    head, body, is_error = result_preview(
        "Bash",
        json.dumps({"stdout": "out\n", "stderr": "err\n"}).encode(),
        False,
    )
    assert head == ""
    assert "out" in body and "[stderr]" in body and "err" in body
    assert is_error is False


def test_error_mark_for_failed_and_interrupted_results():
    _, _, failed = result_preview(
        "Bash", json.dumps({"stdout": "", "is_error": True}).encode(), False
    )
    _, _, interrupted = result_preview(
        "Bash", json.dumps({"stdout": "", "interrupted": True}).encode(), False
    )
    assert failed is True
    assert interrupted is True


def test_read_result_preview_shows_path_and_content():
    head, body, is_error = result_preview(
        "Read",
        json.dumps(
            {"file": {"filePath": "/x.py", "content": "hello", "numLines": 1}}
        ).encode(),
        False,
    )
    assert "/x.py" in head and "1 lines" in head
    assert body == "hello"
    assert is_error is False


def test_edit_call_preview_shows_minus_plus_lines():
    head, body = call_preview(
        "Edit",
        json.dumps(
            {"file_path": "/x.py", "old_string": "a", "new_string": "b"}
        ).encode(),
    )
    assert head == "/x.py"
    assert "- a" in body and "+ b" in body


def test_write_result_preview_shows_structured_patch():
    head, body, _ = result_preview(
        "Write",
        json.dumps(
            {
                "filePath": "/x.py",
                "type": "edit",
                "structuredPatch": [{"lines": ["- a", "+ b"]}],
            }
        ).encode(),
        False,
    )
    assert "/x.py" in head
    assert "- a" in body and "+ b" in body


def test_generic_preview_is_compact_json_without_agent_id():
    head, body = call_preview("Glob", json.dumps({"pattern": "**/*.py"}).encode())
    assert head == "**/*.py"
    _, body, _ = result_preview(
        "Glob", json.dumps({"matches": 2, "agent_id": "abc"}).encode(), False
    )
    assert "agent_id" not in body
    assert "2" in body


def test_elapsed_text_renders_seconds_minutes_hours():
    assert elapsed_text("2026-09-27T16:34:00Z", "2026-09-27T16:34:05Z") == "5.0 s"
    assert elapsed_text("2026-09-27T16:34:00Z", "2026-09-27T16:34:50Z") == "50 s"
    assert elapsed_text("2026-09-27T16:34:00Z", "2026-09-27T16:37:04Z") == "3 min 04 s"
    assert elapsed_text("bad", "2026-09-27T16:34:05Z") == ""


# --- route: Now / Last-call panes from the archive ---------------------------


def test_activity_shows_running_tool_and_last_call():
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    body = client.get("/instances/work/activity").text
    assert "Read" in body
    assert "running" in body
    assert "[main]" in body
    assert "Last call" in body
    assert "Bash" in body
    assert "list files" in body or "ls -la" in body
    assert "log" in body
    assert "/instances/work/attempt/%2342%2F1" in body


def test_activity_shows_model_working_with_last_message():
    lines = [
        _cline("native.tool_call", "Bash [main] -> 0001_tool_call.json"),
        _cline("native.tool_result", "Bash [main] -> 0002_tool_result.json"),
        _cline("native.model_response", "-> 0003_model_response.txt (chars=3)"),
    ]
    files = {
        "0001_tool_call.json": BASH_CALL,
        "0002_tool_result.json": BASH_RESULT,
        "0003_model_response.txt": MODEL_TXT,
    }
    client, _, _ = make_activity_client(lines, files)
    body = client.get("/instances/work/activity").text
    assert "Model is working" in body
    assert "working on the widget" in body


def test_activity_marks_failed_results():
    lines = [
        _cline("native.tool_call", "Bash [main] -> 0001_tool_call.json"),
        _cline("native.tool_result", "Bash [main] -> 0002_tool_result.json"),
    ]
    files = {
        "0001_tool_call.json": BASH_CALL,
        "0002_tool_result.json": json.dumps({"stdout": "", "is_error": True}).encode(),
    }
    client, _, _ = make_activity_client(lines, files)
    body = client.get("/instances/work/activity").text
    assert "error" in body


def test_activity_without_evidence_reads_the_transcript():
    """A coding-agent-shaped archive: lifecycle events plus transcript turns."""
    lines = [
        _cline("claim_opened", "claimed issue #42", at="2026-11-06T08:50:00Z"),
        _cline("native.step", "step started", at="2026-11-06T08:51:00Z"),
    ]
    transcript = "\n".join(
        [
            json.dumps(
                {
                    "kind": "response",
                    "at": "2026-11-06T09:00:00Z",
                    "conversation": "main",
                    "message": {
                        "content": [{"type": "text", "text": "working on the widget"}],
                        "tool_calls": [
                            {"id": "c1", "name": "Bash", "args": {"command": "ls"}}
                        ],
                    },
                }
            ),
            json.dumps(
                {
                    "kind": "request",
                    "at": "2026-11-06T09:01:00Z",
                    "conversation": "main",
                    "new_messages": [
                        {"type": "tool", "tool_call_id": "c1", "content": "a\n"}
                    ],
                }
            ),
        ]
    ).encode()
    client, _, gateway = make_activity_client(
        lines, {"transcript.jsonl": transcript}
    )
    body = client.get("/instances/work/activity").text
    assert "Model is working" in body
    assert "working on the widget" in body
    assert "Last call" in body
    assert "Bash" in body
    # The transcript carries the Evidence in-memory: only two execs ran.
    assert [call[3] for call in gateway.contract_members_calls] == [
        ("events.jsonl",),
        ("transcript.jsonl",),
    ]


def test_activity_fetches_events_then_evidence_in_one_batch():
    client, _, gateway = make_activity_client(_tool_lines(), _tool_files())
    client.get("/instances/work/activity")
    assert gateway.contract_members_calls == [
        ("abc123", "agent", ATTEMPT_ID, ("events.jsonl",)),
        (
            "abc123",
            "agent",
            ATTEMPT_ID,
            (
                "0004_tool_call.json",
                "0001_tool_call.json",
                "0002_tool_result.json",
                "0003_model_response.txt",
            ),
        ),
    ]


def test_fetch_members_reports_a_torn_read_without_a_retry():
    """A member disagreeing with its manifest reads as an error (issue #231).

    The live widget discards a torn read and keeps the last good result
    until the next cycle catches up, so there is no retry within the
    cycle; gateway failures still propagate to the caller.
    """

    async def go():
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            return ControlExec(stdout=b"truncated-tar", stderr=b"", returncode=0)

        result = await fetch_members(fetch, ["events.jsonl"], attempt_id=ATTEMPT_ID)
        assert not result.ok
        assert result.members is None
        assert calls == 1

    asyncio.run(go())


def test_activity_drawer_widget_has_fixed_slot_collapse_and_summary():
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    body = client.get("/instances/work").text
    assert "hx-preserve" in body
    assert 'data-activity-group="activity"' in body
    assert "activity-sum" in body
    assert "Loading activity" in body
    assert "sse:fleet" in body


# --- scroll keeper -----------------------------------------------------------

BODY_KEY = '<div class="activity-body" data-scroll-key="activity-body"'

PANE = re.compile(r'<pre[^>]*class="activity-io[^"]*"[^>]*>')
KEY = re.compile(r'data-scroll-key="([^"]+)"')


def pane_keys(html):
    """Every call/response pane carries a key identifying its call."""
    panes = PANE.findall(html)
    assert panes, "expected call/response panes in the activity fragment"
    keys = []
    for pane in panes:
        match = KEY.search(pane)
        assert match, f"scroll container without a stable key: {pane}"
        keys.append(match.group(1))
    return keys


def test_activity_body_carries_stable_key_across_poll_cycles():
    """The drawer keeps the same body key on every `sse:fleet` refresh."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    for _ in range(2):
        body = client.get("/instances/work").text
        assert BODY_KEY in body


def test_every_pane_in_activity_fragment_is_keyed_per_call():
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    html = client.get("/instances/work/activity").text
    assert pane_keys(html) == [
        "activity-now-0004_tool_call.json",
        "activity-last-call-0001_tool_call.json",
        "activity-last-response-0002_tool_result.json",
    ]


def test_same_call_keeps_same_keys():
    """Consecutive poll cycles re-render the identical key set."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    first = pane_keys(client.get("/instances/work/activity").text)
    second = pane_keys(client.get("/instances/work/activity").text)
    assert first == second


def test_new_current_call_gets_a_new_now_key():
    """A new "Now" call starts at the top; the untouched Last call holds."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    before = pane_keys(client.get("/instances/work/activity").text)

    lines = [
        *_tool_lines(),
        _cline("native.model_response", "-> 0005_model_response.txt (chars=3)"),
        _cline(
            "native.tool_call",
            "Edit [main] -> 0006_tool_call.json",
            at="2026-11-06T09:03:00Z",
        ),
    ]
    files = {
        **_tool_files(),
        "0005_model_response.txt": MODEL_TXT,
        "0006_tool_call.json": json.dumps(
            {"file_path": "/x.py", "old_string": "a", "new_string": "b"}
        ).encode(),
    }
    client, _, _ = make_activity_client(lines, files)
    after = pane_keys(client.get("/instances/work/activity").text)

    assert "activity-now-0006_tool_call.json" in after
    assert "activity-now-0004_tool_call.json" not in after
    assert "activity-last-call-0001_tool_call.json" in after
    assert "activity-last-response-0002_tool_result.json" in after
    assert before != after


def test_new_last_call_gets_new_last_keys():
    """A new "Last call" pair starts at the top; the same "Now" holds."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    before = pane_keys(client.get("/instances/work/activity").text)
    assert "activity-last-call-0001_tool_call.json" in before

    lines = [
        _cline(
            "native.tool_call",
            "Bash [main] -> 0011_tool_call.json",
            at="2026-11-06T09:00:00Z",
        ),
        _cline(
            "native.tool_result",
            "Bash [main] -> 0012_tool_result.json",
            at="2026-11-06T09:00:09Z",
        ),
        _cline("native.model_response", "-> 0013_model_response.txt (chars=3)"),
        _cline(
            "native.tool_call",
            "Read [main] -> 0004_tool_call.json",
            at="2026-11-06T09:02:00Z",
        ),
    ]
    files = {
        "0011_tool_call.json": BASH_CALL,
        "0012_tool_result.json": BASH_RESULT,
        "0013_model_response.txt": MODEL_TXT,
        "0004_tool_call.json": json.dumps({"file_path": "/x.py"}).encode(),
    }
    client, _, _ = make_activity_client(lines, files)
    after = pane_keys(client.get("/instances/work/activity").text)

    assert "activity-last-call-0011_tool_call.json" in after
    assert "activity-last-response-0012_tool_result.json" in after
    assert "activity-last-call-0001_tool_call.json" not in after
    assert "activity-now-0004_tool_call.json" in after
    assert before != after


def test_activity_fragment_starts_fresh_without_stored_positions():
    """No pane persists scroll in storage: a reload starts at the top."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    html = client.get("/instances/work/activity").text
    for pane in PANE.findall(html):
        assert "localStorage" not in pane
        assert "sessionStorage" not in pane
    assert "localStorage" not in html
    assert "sessionStorage" not in html


def test_collapse_and_live_summary_keep_working():
    """The scroll keys do not disturb the collapse state or live summary."""
    client, _, _ = make_activity_client(_tool_lines(), _tool_files())
    drawer = client.get("/instances/work").text
    assert BODY_KEY in drawer
    assert "hx-preserve" in drawer
    assert 'data-activity-group="activity"' in drawer
    assert "activity-sum" in drawer
    assert "sse:fleet" in drawer
    assert 'hx-swap="innerHTML"' in drawer
    assert "hx-swap=\"innerHTML scroll" not in drawer
    assert "hx-swap=\"innerHTML show" not in drawer
    fragment = client.get("/instances/work/activity").text
    assert "activity-sum" in fragment


# --- time-unknown note --------------------------------------------------------


def _paired_lines(call_ts, result_ts):
    return _parsed(
        [
            _ev(
                "tool_call",
                "Bash [main] -> 0001_tool_call.json",
                timestamp=call_ts,
            ),
            _ev(
                "tool_result",
                "Bash [main] -> 0002_tool_result.json",
                timestamp=result_ts,
            ),
        ]
    )


def test_find_activity_marks_undated_last_call_time_unknown():
    dated = _paired_lines("2026-09-27T16:34:00Z", "2026-09-27T16:34:09Z")
    assert find_activity(dated).time_unknown is False
    assert find_activity(dated).last_call is not None
    undated = _paired_lines("", "")
    assert find_activity(undated).time_unknown is True
    assert find_activity(undated).last_call is not None
    mixed = _paired_lines("", "2026-09-27T16:34:09Z")
    assert find_activity(mixed).last_call is not None
    assert find_activity(mixed).time_unknown is True
    lone = _parsed([_ev("model_response", "-> 0001_model_response.txt")])
    assert find_activity(lone).last_call is None
    assert find_activity(lone).time_unknown is False


def _manifest_pair(call_ts, result_ts="2026-11-21T09:00:06Z"):
    return TimelineAction(
        key="a0",
        call=ActionMember(
            path="c.json",
            kind="tool_call",
            role="call",
            timestamp_text=call_ts,
        ),
        result=ActionMember(
            path="r.json",
            kind="tool_result",
            role="result",
            timestamp_text=result_ts,
        ),
        paired_exact=True,
        timestamp_text=call_ts or result_ts,
    )


def test_find_manifest_activity_marks_undated_last_call_time_unknown():
    dated = find_manifest_activity((_manifest_pair("2026-11-21T09:00:05Z"),))
    assert dated.last_call is not None and dated.time_unknown is False
    undated = find_manifest_activity((_manifest_pair(""),))
    assert undated.last_call is not None and undated.time_unknown is True
    mixed = find_manifest_activity(
        (_manifest_pair("", result_ts="2026-11-21T09:00:06Z"),)
    )
    assert mixed.time_unknown is True and mixed.last_call is not None
    output_only = TimelineAction(
        key="a0",
        output=ActionMember(
            path="m.json",
            kind="model_output",
            role="output",
            timestamp_text="",
        ),
    )
    assert find_manifest_activity((output_only,)).time_unknown is False
    assert find_manifest_activity(()).state == "empty"


def test_activity_drawer_names_unknown_last_call_time():
    undated = [
        _cline(
            "native.tool_call", "Bash [main] -> 0001_tool_call.json", at=""
        ),
        _cline(
            "native.tool_result", "Bash [main] -> 0002_tool_result.json", at=""
        ),
        _cline(
            "native.model_response",
            "-> 0003_model_response.txt (chars=3)",
            at="",
        ),
    ]
    client, _, _ = make_activity_client(undated, _tool_files())
    assert "Last call time is unknown." in client.get(
        "/instances/work/activity"
    ).text
    dated, _, _ = make_activity_client(_tool_lines(), _tool_files())
    assert "Last call time is unknown." not in dated.get(
        "/instances/work/activity"
    ).text


# --- action-mode cache: app-scoped -------------------------------------------


def test_action_mode_cache_refreshes_and_evicts_oldest_first():
    cache = ActionModeCache(limit=2)
    assert cache.known("work", "#42/1") is None
    cache.remember("work", "#42/1", False)
    assert cache.known("work", "#42/1") is False
    cache.remember("work", "#42/1", True)
    assert cache.known("work", "#42/1") is True
    cache.remember("work", "#43/1", True)
    cache.remember("work", "#44/1", True)
    assert cache.known("work", "#42/1") is None
    assert cache.known("work", "#44/1") is True


def test_action_mode_cache_is_scoped_to_one_app():
    def _app():
        return create_app(
            state=FleetState(),
            settings=Settings(poll_interval=5.0),
            gateway=FakeGateway([]),
            start_poller=False,
        )

    first, second = _app(), _app()
    assert first.state.action_mode_cache is not second.state.action_mode_cache
    first.state.action_mode_cache.remember("work", "#42/1", True)
    assert second.state.action_mode_cache.known("work", "#42/1") is None
    assert first.state.action_mode_cache.known("work", "#42/1") is True
