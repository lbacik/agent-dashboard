"""Fleet state transitions and the background poll loop (via run_cycle)."""

import asyncio
import json
import time

from fake_gateway import FakeGateway

from agent_dashboard.collector import GOOD, InstancePoll, PollOutcome, run_cycle
from agent_dashboard.fleet import FleetRow, FleetState, poll_forever
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    DiscoveryTimeoutError,
    GatewayError,
    ManagedInstance,
)


def _result(name: str) -> dict:
    """The ``result`` of a pinned package ``status`` fixture."""
    from agent_operator_contract import documents

    return json.loads(documents.load_fixture(name)["stdout"])["result"]


def _contract_instance(
    name: str, cid: str, raw_state: str = "running"
) -> ManagedInstance:
    return ManagedInstance(
        name,
        cid,
        raw_state,
        path=CONTRACT_PATH,
        instance=name,
        exec_user="agent",
        backend="coding-agent",
    )


def good_poll(now: float = 1000.0) -> InstancePoll:
    return InstancePoll(PollOutcome(GOOD, "", now), {"schema_version": 1})


def run(state: FleetState, gateway: FakeGateway, **kwargs) -> None:
    kwargs.setdefault("now", 1000.0)
    asyncio.run(run_cycle(state, gateway, **kwargs))


def test_refresh_replaces_rows():
    state = FleetState()
    gateway = FakeGateway(
        [
            _contract_instance("b", "bbb222", "running"),
            _contract_instance("a", "aaa111", "exited"),
        ]
    )
    run(state, gateway)
    rows, error = asyncio.run(state.snapshot())
    assert error is None
    # Rows sort by attention rank: the running row (poll failure,
    # unreachable) outranks the stopped offline row.
    assert [(r.name, r.state) for r in rows] == [
        ("b", "running"),
        ("a", "not running"),
    ]


def test_removed_container_disappears_next_cycle():
    state = FleetState()
    gateway = FakeGateway([_contract_instance("gone", "aaa111")])
    run(state, gateway)
    gateway.set_rows([])
    run(state, gateway)
    rows, _ = asyncio.run(state.snapshot())
    assert rows == []


def test_discovery_failure_records_reason_and_keeps_rows():
    state = FleetState()
    gateway = FakeGateway([_contract_instance("keep", "aaa111")])
    run(state, gateway)
    gateway._error = DiscoveryTimeoutError("docker ps timed out")
    run(state, gateway)
    rows, error = asyncio.run(state.snapshot())
    assert error == "docker ps timed out"
    assert [r.name for r in rows] == ["keep"]


def test_recovery_clears_error():
    state = FleetState()
    gateway = FakeGateway(error=GatewayError("boom"))
    run(state, gateway)
    _, error = asyncio.run(state.snapshot())
    assert error == "boom"
    gateway._error = None
    run(state, gateway)
    _, error = asyncio.run(state.snapshot())
    assert error is None


def test_recreated_container_drops_snapshot_but_keeps_row():
    state = FleetState()
    gateway = FakeGateway([_contract_instance("w", "aaa111")])
    gateway.set_contract_snapshot("aaa111", _result("status-idle"))
    run(state, gateway, now=1000.0)
    rows, _ = asyncio.run(state.snapshot(now=1005.0))
    assert rows[0].has_snapshot is True
    gateway.set_rows([_contract_instance("w", "bbb222")])
    gateway.set_contract_snapshot("bbb222", _result("status-idle"))
    run(state, gateway, now=1010.0)
    rows, _ = asyncio.run(state.snapshot(now=1015.0))
    assert rows[0].container_id == "bbb222"
    assert rows[0].snapshot_age == 5.0
    assert rows[0].has_snapshot is True


def test_apply_cycle_marks_not_running_without_exec():
    state = FleetState()
    asyncio.run(
        state.apply_cycle(
            [_contract_instance("down", "aaa111", "exited")], {}, now=1000.0
        )
    )
    rows, _ = asyncio.run(state.snapshot())
    assert [(r.name, r.reach) for r in rows] == [("down", "not running")]


def test_poll_forever_runs_every_interval():
    async def scenario():
        state = FleetState()
        gateway = FakeGateway([_contract_instance("a", "aaa111")])
        stop = asyncio.Event()
        task = asyncio.create_task(poll_forever(state, gateway, 0.05, stop))
        await asyncio.sleep(0.16)
        stop.set()
        await task
        return gateway.list_calls

    calls = asyncio.run(scenario())
    assert calls >= 2


def test_poll_forever_cycles_never_overlap():
    """Slow cycle + short interval: next cycle starts after the last finished."""
    starts: list[float] = []

    class SlowGateway(FakeGateway):
        async def list_instances(self):
            starts.append(time.monotonic())
            await asyncio.sleep(0.12)
            return list(self._rows)

    async def scenario():
        state = FleetState()
        gateway = SlowGateway([_contract_instance("a", "aaa111")])
        stop = asyncio.Event()
        task = asyncio.create_task(poll_forever(state, gateway, 0.05, stop))
        await asyncio.sleep(0.4)
        stop.set()
        await task

    asyncio.run(scenario())
    assert len(starts) >= 2
    for first, second in zip(starts, starts[1:]):
        assert second - first >= 0.12


def test_poll_forever_uses_start_based_scheduling():
    """Fast cycle + long interval: gaps match the interval, not the runtime."""
    starts: list[float] = []

    class TimingGateway(FakeGateway):
        async def list_instances(self):
            starts.append(time.monotonic())
            return list(self._rows)

    async def scenario():
        state = FleetState()
        gateway = TimingGateway([_contract_instance("a", "aaa111")])
        stop = asyncio.Event()
        task = asyncio.create_task(poll_forever(state, gateway, 0.1, stop))
        await asyncio.sleep(0.35)
        stop.set()
        await task

    asyncio.run(scenario())
    assert len(starts) >= 3
    for first, second in zip(starts, starts[1:]):
        assert 0.09 <= second - first <= 0.2


def test_legacy_live_url_view_model_is_gone():
    """The legacy Live-button view model was retired with the legacy path.

    Fleet rows no longer carry ``live_url``/``live_issue``: the running row
    opens the drawer (which links the logs) and the Live button is gone.
    """
    assert not hasattr(FleetRow, "live_url")
    assert "live_url" not in FleetRow.__dataclass_fields__
    assert "live_issue" not in FleetRow.__dataclass_fields__
