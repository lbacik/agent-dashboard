"""Issue #231: the live Activity widget shares one throttled export.

An open instance drawer refreshed the Attempt Archive on every poll cycle
(2-3 ``attempts export`` execs per viewer every 5 s). The widget now keeps
only the last verified rendered view between reads: a cheap Status
Snapshot change signal skips the export while the attempt is idle, a
configurable Activity minimum interval (separate from ``poll_interval``)
bounds active refreshes, one per-key refresh lock shares them across tabs
and viewers, and the gateway serializes exports per container. A torn read
is discarded, never retried, and the last good view stays.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fake_gateway import FakeGateway
from test_contract_parity import (
    ARCHIVE,
    ATTEMPT,
    CONTRACT_CID,
    _contract_result,
    _make_client,
    _tar,
)

from agent_dashboard.app import create_app
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import (
    DEFAULT_ACTIVITY_INTERVAL,
    Settings,
    load_settings,
)
from agent_dashboard.contract_activity_cache import (
    ContractActivityCache,
    activity_signal,
)
from agent_dashboard.contract_status import read_contract_snapshot
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    ControlExec,
    DockerGateway,
    ManagedInstance,
)

ACTIVITY_URL = "/instances/web-0/activity"
CACHE_KEY = ("web-0", CONTRACT_CID, ATTEMPT)

ROOT = Path(__file__).resolve().parents[1]


def _store(client):
    """The Activity cache of one test app (per-app, like the route uses)."""
    return client.app.state.contract_activity_cache


def _served(client, gateway):
    """One Activity refresh: the body plus the export count so far."""
    body = client.get(ACTIVITY_URL).text
    assert 'class="activity-now activity-now-tool"' in body
    return body, len(gateway.contract_members_calls)


# --- the Activity interval setting -------------------------------------------------


def test_activity_interval_defaults_to_fifteen_seconds():
    assert DEFAULT_ACTIVITY_INTERVAL == 15.0
    assert load_settings([]).activity_interval == 15.0
    assert Settings().activity_interval == 15.0


def test_activity_interval_configurable(monkeypatch):
    assert load_settings(["--activity-interval", "30"]).activity_interval == 30.0
    monkeypatch.setenv("AGENT_DASHBOARD_ACTIVITY_INTERVAL", "20")
    assert load_settings([]).activity_interval == 20.0


@pytest.mark.parametrize("bad", ["0", "-5"])
def test_activity_interval_rejects_non_positive_values(bad):
    with pytest.raises(ValueError):
        load_settings(["--activity-interval", bad])


def test_activity_interval_rejects_a_non_number_env(monkeypatch):
    monkeypatch.setenv("AGENT_DASHBOARD_ACTIVITY_INTERVAL", "nope")
    with pytest.raises(ValueError):
        load_settings([])


# --- the change signal -------------------------------------------------------------


def test_idle_signal_is_complete_and_stable():
    first = activity_signal(read_contract_snapshot(_contract_result(now=time.time())).current)
    second = activity_signal(
        read_contract_snapshot(_contract_result(now=time.time())).current
    )
    assert first[1] is True
    assert first[0] == second[0]


def test_signal_changes_with_the_attempt():
    before = activity_signal(
        read_contract_snapshot(_contract_result(now=time.time())).current
    )
    moved = _contract_result(now=time.time())
    moved["current_attempt"]["native_phase"] = "tool_running"
    after = activity_signal(read_contract_snapshot(moved).current)
    assert after[1] is True
    assert after[0] != before[0]


def test_missing_fields_are_never_proof_of_inactivity():
    """A snapshot without a timestamp cannot prove idleness: incomplete."""
    result = _contract_result(now=time.time())
    result["current_attempt"]["last_activity_at"] = None
    signal, complete = activity_signal(read_contract_snapshot(result).current)
    assert complete is False
    assert signal[0] == result["current_attempt"]["attempt_id"]


def test_signal_never_raises():
    assert activity_signal(None) == ((None,), False)
    assert activity_signal(object()) == ((None,), False)


# --- the retained view: idle costs no exports --------------------------------------


def test_idle_attempt_serves_repeat_refreshes_without_exports():
    """One tab, idle attempt: the second cycle costs no ``attempts export``."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    _, first = _served(client, gateway)
    assert first == 2  # the events, then the Evidence in one export
    _, second = _served(client, gateway)
    assert second == first


def test_repeat_refreshes_cost_one_cycle_no_matter_how_many_viewers():
    """N tabs or viewers cost the same as one: every repeat is served cached."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    for _ in range(3):
        body, _ = _served(client, gateway)
        assert "<strong>Bash</strong>" in body
    assert len(gateway.contract_members_calls) == 2


def test_complete_signal_skips_the_export_even_after_the_interval():
    """Idle past the interval still exports nothing: the signal did not move."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    _, first = _served(client, gateway)
    _store(client).get(CACHE_KEY).built_at -= 3600.0
    _, second = _served(client, gateway)
    assert second == first


def test_incomplete_signal_reexports_once_the_interval_elapsed():
    """Missing fields never prove idleness: after the interval, re-export."""
    at = time.time()
    contract = _contract_result(now=at)
    contract["current_attempt"]["last_activity_at"] = None
    client, gateway = _make_client(now=at, contract=contract)
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    client.get(ACTIVITY_URL)
    first = len(gateway.contract_members_calls)
    assert first == 2
    _store(client).get(CACHE_KEY).built_at -= 3600.0
    body = client.get(ACTIVITY_URL).text
    assert 'class="activity-now activity-now-tool"' in body
    assert len(gateway.contract_members_calls) == first + 2


def test_changed_signal_within_the_interval_serves_the_cached_view():
    """Active but throttled: a moved signal alone does not trigger exports."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    _, first = _served(client, gateway)
    _store(client).get(CACHE_KEY).signal = ("moved-on",)
    body = client.get(ACTIVITY_URL).text
    assert "<strong>Bash</strong>" in body
    assert len(gateway.contract_members_calls) == first


def test_changed_signal_after_the_interval_reexports_once():
    """Active past the interval: exactly one fresh cycle, no pile-up."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    _, first = _served(client, gateway)
    entry = _store(client).get(CACHE_KEY)
    entry.signal = ("moved-on",)
    entry.built_at -= 3600.0
    body = client.get(ACTIVITY_URL).text
    assert 'class="activity-now activity-now-tool"' in body
    assert len(gateway.contract_members_calls) == first + 2


# --- torn reads keep the last good result ------------------------------------------


def test_torn_export_keeps_the_last_good_result_without_a_retry():
    """A torn read mid-refresh costs one export and never replaces the view."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    good, first = _served(client, gateway)
    torn = _tar(
        {"events.jsonl": b"one\ntwo\n"}, listed={"events.jsonl": b"one\n"}
    )

    async def torn_export(container_id, exec_user, attempt_id, paths, *, timeout=None):
        gateway.contract_members_calls.append(
            (container_id, exec_user, attempt_id, tuple(paths))
        )
        return ControlExec(stdout=torn, stderr=b"", returncode=0)

    gateway.contract_attempt_export_members = torn_export  # type: ignore[method-assign]
    entry = _store(client).get(CACHE_KEY)
    entry.signal = ("moved-on",)
    entry.built_at -= 3600.0
    body = client.get(ACTIVITY_URL).text
    # The last good panes stay, from the retained view rather than an error.
    assert "<strong>Bash</strong>" in body
    assert "Tool calls unavailable" not in body
    # One export (the torn events read): discarded, never retried here.
    assert len(gateway.contract_members_calls) == first + 1
    # The retained view still holds the verified Evidence, not the torn read.
    assert "0005_tool_call.json" in _store(client).get(CACHE_KEY).files


# --- one refresh lock per key, shared by concurrent viewers ------------------------


def test_refresh_locks_are_shared_per_key():
    store = ContractActivityCache()
    assert store.lock_for(CACHE_KEY) is store.lock_for(CACHE_KEY)
    assert store.lock_for(CACHE_KEY) is not store.lock_for(("other", "cid", "aid"))


def test_cache_never_raises_and_evicts_the_oldest_first():
    store = ContractActivityCache()
    assert store.get(("missing",)) is None
    assert store.get(["unhashable"]) is None  # type: ignore[list-item]
    assert store.age(("missing",)) is None
    store.set(["unhashable"], (), False, None, None)  # type: ignore[list-item]
    assert store.get(["unhashable"]) is None  # type: ignore[list-item]
    for n in range(300):
        store.set((f"instance-{n}",), (n,), True, None, None)
    assert store.get(("instance-0",)) is None
    assert store.get(("instance-299",)) is not None
    store.clear()
    assert store.get(("instance-299",)) is None


# --- per-container export single-flight in the gateway ------------------------------


class _TrackingRunner:
    """A process runner that records peak concurrency (issue #231)."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.in_flight = 0
        self.peak = 0
        self.calls: list[list[str]] = []

    async def run(self, argv, *, timeout, timeout_error):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.in_flight -= 1
        self.calls.append(argv)
        return ControlExec(stdout=b"{}", stderr=b"", returncode=0)


def test_concurrent_exports_for_one_container_never_overlap():
    """At most one ``attempts export`` exec in flight per container."""
    runner = _TrackingRunner()
    gateway = DockerGateway(process_runner=runner)

    async def main():
        await asyncio.gather(
            *[
                gateway.contract_attempt_export_members(
                    "abc123", "agent", "att-1", ["events.jsonl"]
                )
                for _ in range(5)
            ]
        )

    asyncio.run(main())
    assert runner.peak == 1
    assert len(runner.calls) == 5


def test_single_and_multi_member_exports_share_the_container_lock():
    """Both export methods serialize on the same per-container lock."""
    runner = _TrackingRunner()
    gateway = DockerGateway(process_runner=runner)

    async def main():
        await asyncio.gather(
            gateway.contract_attempt_export(
                "abc123", "agent", "att-1", "events.jsonl"
            ),
            gateway.contract_attempt_export_members(
                "abc123", "agent", "att-1", ["transcript.jsonl"]
            ),
            gateway.contract_attempt_export(
                "abc123", "agent", "att-1", "events.jsonl"
            ),
        )

    asyncio.run(main())
    assert runner.peak == 1
    assert len(runner.calls) == 3


def test_exports_for_different_containers_do_not_block_each_other():
    runner = _TrackingRunner()
    gateway = DockerGateway(process_runner=runner)

    async def main():
        await asyncio.gather(
            gateway.contract_attempt_export("aaa111", "agent", "att-1", "events.jsonl"),
            gateway.contract_attempt_export("bbb222", "agent", "att-1", "events.jsonl"),
        )

    asyncio.run(main())
    assert runner.peak == 2


# --- pause while nobody watches ------------------------------------------------------


def test_activity_refresh_pauses_while_hidden_or_collapsed():
    """Both Activity slots skip the SSE refresh with no visible open widget."""
    template = (ROOT / "src/agent_dashboard/templates/_drawer.html").read_text()
    guard = (
        "sse:fleet[document.visibilityState === 'visible' "
        "&& (!this.closest('details') || this.closest('details').open)]"
    )
    assert template.count(guard) == 2
    assert "hx-trigger=\"load, sse:fleet\"" not in template.replace(
        "sse:fleet[!this.querySelector('.ctl-confirm') "
        "&& !this.contains(document.activeElement)]",
        "",
    )


def test_activity_requests_are_cancelled_while_hidden_or_collapsed():
    """The drawer guard cancels stray `/activity` requests with no watcher."""
    script = (ROOT / "src/agent_dashboard/static/drawer.js").read_text()
    assert "htmx:configRequest" in script
    assert "/activity" in script
    assert "visibilityState" in script
    assert "closest(\"details\")" in script or "closest('details')" in script


# --- the retained view is keyed by container and attempt ------------------------------


def test_retained_view_is_keyed_by_container_and_attempt():
    """A replaced container or attempt never inherits the old rendered view."""
    at = time.time()
    gateway = FakeGateway(
        [
            ManagedInstance(
                "web-0",
                CONTRACT_CID,
                "running",
                path=CONTRACT_PATH,
                instance="web-0",
                exec_user="agent",
                backend="simple-coding-agent",
            ),
        ]
    )
    gateway.set_contract_snapshot(CONTRACT_CID, _contract_result(now=at))
    state = FleetState()
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=at))
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    from fastapi.testclient import TestClient

    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    body = client.get(ACTIVITY_URL).text
    assert 'class="activity-now activity-now-tool"' in body
    assert _store(client).get(("web-0", "other-container", ATTEMPT)) is None
    assert _store(client).get(("web-0", CONTRACT_CID, "other-attempt")) is None
    assert _store(client).get(CACHE_KEY) is not None


def test_sealed_only_cache_still_holds_no_raw_tar_bytes():
    """The retained view keeps derived rows and previews, never tar bytes."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    client.get(ACTIVITY_URL)
    entry = _store(client).get(CACHE_KEY)
    assert entry is not None and entry.activity is not None
    assert entry.files
    assert all(isinstance(data, bytes) for data in entry.files.values())
    assert not any(b"ustar" in data for data in entry.files.values())
