"""Fleet overview aggregation: per-instance contract outcomes over a range.

Aggregates every managed instance's contract attempt summaries (grouped by
``outcome.label``) for the fleet page's lazily loaded overview panel. The
panel reads online ``attempts list`` pages through the shared contract
history reader; one failing instance is listed outside the totals instead
of breaking them, and contract attempts count as missing cost data, never
zero. Rows without a readable contract snapshot are never read.
Vocabulary: Managed instance, Reach, Attention rank.
"""

from __future__ import annotations

import asyncio
import json
import time

from fake_gateway import FakeGateway
from fastapi.testclient import TestClient

from agent_dashboard.app import create_app
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import Settings
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    UNSUPPORTED_NO_CONTRACT_LABEL,
    GatewayError,
    ManagedInstance,
)
from agent_dashboard.overview import NO_COST_DATA, collect_overview, overview_legend
from agent_dashboard.range_stats import RangeSpec


def _iso(days_ago, now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days_ago * 86400))


def _attempt(attempt_id, issue, started, finished=None, *, label="Delivered"):
    sealed = finished is not None
    entry = {
        "attempt_id": attempt_id,
        "issue": {"number": issue, "title": f"Issue {issue}"},
        "started_at": started,
        "finished_at": finished,
        "lifecycle_state": "finished" if finished else "running",
        "outcome": {"label": label, "native": label.lower(), "reason": None},
        "attention_required": False,
        "sealed": sealed,
        "delivery": None,
    }
    if sealed:
        entry["sealed_at"] = finished
    return entry


def _envelope(attempts, next_cursor=None):
    return {
        "contract": "1.0",
        "ok": True,
        "result": {"attempts": attempts, "next_cursor": next_cursor},
    }


def _status_result():
    """One pinned package ``status`` result (the snapshot payload)."""
    from agent_operator_contract import documents

    return json.loads(documents.load_fixture("status-idle")["stdout"])["result"]


def make_overview_client(pages=None, names=("alpha", "beta"), now=None):
    """A client with running contract instances and scripted attempt lists."""
    now = time.time() if now is None else now
    state = FleetState()
    instances = [
        ManagedInstance(
            name,
            f"abc{name}",
            "running",
            path=CONTRACT_PATH,
            instance=name,
            exec_user="agent",
            backend="coding-agent",
        )
        for name in names
    ]
    gateway = FakeGateway(instances)
    for inst in instances:
        gateway.set_contract_snapshot(inst.container_id, _status_result())
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    for container_id, scripted in (pages or {}).items():
        gateway.set_contract_attempts(container_id, scripted)
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), state, gateway, now


def two_instance_pages(now):
    return {
        "abcalpha": {
            None: _envelope(
                [
                    _attempt("#1/1", 1, _iso(1, now), _iso(1, now), label="Delivered"),
                    _attempt("#2/1", 2, _iso(2, now), _iso(2, now), label="No Changes"),
                    _attempt("#3/1", 3, _iso(40, now), _iso(40, now), label="Delivered"),
                ]
            )
        },
        "abcbeta": {
            None: _envelope(
                [_attempt("#9/1", 9, _iso(3, now), _iso(3, now), label="Handoff")]
            )
        },
    }


def _rows(state, now):
    rows, error = asyncio.run(state.snapshot(now=now))
    assert error is None
    return rows


# --- aggregation -------------------------------------------------------------


def test_overview_aggregates_outcomes_with_no_cost_data():
    now = time.time()
    _, state, gateway, _ = make_overview_client(two_instance_pages(now), now=now)
    overview = asyncio.run(
        collect_overview(_rows(state, now), gateway, spec=RangeSpec(), now=now)
    )
    assert overview.readable == 2
    assert overview.unreadable == 0
    assert overview.total_with == 0
    assert overview.total_cost == 0.0
    by_name = {row.name: row for row in overview.rows}
    assert by_name["alpha"].shown == 2
    assert by_name["alpha"].counts.get("delivered") == 1
    assert by_name["beta"].shown == 1
    assert by_name["beta"].cost_text == NO_COST_DATA
    assert by_name["alpha"].cost_missing == 2
    assert "Delivered" in overview.contract_labels.values()
    assert [entry.label for entry in overview_legend(overview)] == sorted(
        entry.label for entry in overview_legend(overview)
    )


def test_overview_empty_range_reads_no_attempts_in_window():
    now = time.time()
    _, state, gateway, _ = make_overview_client(
        {
            "abcalpha": {
                None: _envelope(
                    [_attempt("#3/1", 3, _iso(40, now), _iso(40, now), label="Delivered")]
                )
            },
            "abcbeta": {None: _envelope([])},
        },
        now=now,
    )
    overview = asyncio.run(
        collect_overview(
            _rows(state, now), gateway, spec=RangeSpec(preset="7d"), now=now
        )
    )
    by_name = {row.name: row for row in overview.rows}
    assert by_name["alpha"].shown == 0
    assert by_name["alpha"].cost_text == "No attempts in this window"
    assert overview.total_attempts == 0


def test_overview_unreadable_instance_stays_outside_totals():
    now = time.time()
    _, state, gateway, _ = make_overview_client(two_instance_pages(now), now=now)
    gateway.set_contract_attempts("abcbeta", {None: GatewayError("no socket")})
    overview = asyncio.run(
        collect_overview(_rows(state, now), gateway, spec=RangeSpec(), now=now)
    )
    assert overview.readable == 1
    assert overview.unreadable == 1
    assert overview.total_attempts == 2
    bad = next(row for row in overview.rows if not row.ok)
    assert bad.name == "beta"
    assert "Could not read the Attempt list: no socket" in (bad.error or "")


def test_overview_row_without_contract_snapshot_is_never_read():
    now = time.time()
    state = FleetState()
    instances = [
        ManagedInstance(
            "alpha",
            "abcalpha",
            "running",
            path=CONTRACT_PATH,
            instance="alpha",
            exec_user="agent",
            backend="coding-agent",
        ),
        ManagedInstance(
            "legacy",
            "abclegacy",
            "running",
            note=UNSUPPORTED_NO_CONTRACT_LABEL,
        ),
    ]
    gateway = FakeGateway(instances)
    gateway.set_contract_snapshot("abcalpha", _status_result())
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    gateway.set_contract_attempts(
        "abcalpha",
        {
            None: _envelope(
                [_attempt("#1/1", 1, _iso(1, now), _iso(1, now), label="Delivered")]
            )
        },
    )
    overview = asyncio.run(
        collect_overview(_rows(state, now), gateway, spec=RangeSpec(), now=now)
    )
    assert overview.readable == 1
    assert overview.unreadable == 1
    bad = next(row for row in overview.rows if row.name == "legacy")
    assert not bad.ok
    assert "not a readable contract instance" in (bad.error or "")
    assert gateway.contract_attempts_calls == [("abcalpha", "agent", 100, None)]


# --- panel route ---------------------------------------------------------------


def test_panel_renders_without_reading_on_fleet_page():
    client, _, _, _ = make_overview_client({})
    body = client.get("/").text
    assert 'hx-get="/overview"' in body
    assert "Outcomes per instance" not in body
