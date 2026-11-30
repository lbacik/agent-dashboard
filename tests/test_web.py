import asyncio
import copy
import json
import re
import time

import pytest
from agent_operator_contract import documents
from fake_gateway import FakeGateway
from fastapi.testclient import TestClient

from agent_dashboard.app import ALLOWED_HOSTS, create_app, host_allowed
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import Settings
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    UNSUPPORTED_NO_CONTRACT_LABEL,
    GatewayError,
    ManagedInstance,
)


def _result(name: str) -> dict:
    """The ``result`` of a pinned package ``status`` fixture."""
    return json.loads(documents.load_fixture(name)["stdout"])["result"]


def _reply(name: str):
    """The pinned package fixture as ``(stdout, exit_code)``."""
    fixture = documents.load_fixture(name)
    return fixture["stdout"].encode("utf-8"), fixture["exit_code"]


def _contract_instance(name: str, cid: str, state: str = "running") -> ManagedInstance:
    return ManagedInstance(
        name,
        cid,
        state,
        path=CONTRACT_PATH,
        instance=name,
        exec_user="agent",
        backend="coding-agent",
    )


def _fresh_result(result: dict, now: float) -> dict:
    """Stamp a result's clocks at `now`: section staleness is wall-clock, so
    the November fixtures would otherwise read as stale against today."""
    result = copy.deepcopy(result)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    result["generated_at"] = stamp
    for section in ("instance", "intake"):
        part = result.get(section)
        if isinstance(part, dict):
            part["observed_at"] = stamp
    current = result.get("current_attempt")
    if isinstance(current, dict) and "observed_at" in current:
        current["observed_at"] = stamp
    return result


def make_fleet_client(snapshots: dict[str, dict]):
    """A client whose running instances report the given results (one cycle)."""
    now = time.time()
    state = FleetState()
    cids = {name: f"{index + 1:06x}" for index, name in enumerate(snapshots)}
    gateway = FakeGateway(
        [_contract_instance(name, cids[name]) for name in snapshots]
    )
    for name, result in snapshots.items():
        gateway.set_contract_snapshot(cids[name], _fresh_result(result, now))
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), state, gateway


def make_client(rows=None, error=None, **kwargs):
    """Build a client over a state populated by discovery (no polling yet)."""
    state = FleetState()
    instances = []
    for index, row in enumerate(rows or []):
        if isinstance(row, ManagedInstance):
            instances.append(row)
        else:
            name, container_state = row
            raw = "running" if container_state == "running" else "exited"
            instances.append(
                _contract_instance(name, f"a{index:05x}", raw)
                if raw == "running"
                else ManagedInstance(
                    name,
                    f"a{index:05x}",
                    raw,
                    path=CONTRACT_PATH,
                    instance=name,
                    exec_user="agent",
                    backend="coding-agent",
                )
            )
    asyncio.run(state.apply_cycle(instances, {}, now=1000.0))
    if error is not None:
        asyncio.run(state.set_discovery_error(error))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=FakeGateway(),
        start_poller=False,
        **kwargs,
    )
    return TestClient(app, base_url="http://localhost"), state


def make_live_client(now=None):
    """A client whose fleet ran one good contract cycle at `now`.

    `aaa111` reports a good status snapshot, `bbb222` carries only the
    legacy role label (never polled), `ccc333` is stopped.
    """
    now = time.time() if now is None else now
    state = FleetState()
    gateway = FakeGateway(
        [
            _contract_instance("worker-up", "aaa111"),
            ManagedInstance(
                "worker-old", "bbb222", "running", note=UNSUPPORTED_NO_CONTRACT_LABEL
            ),
            _contract_instance("worker-down", "ccc333", "exited"),
        ]
    )
    gateway.set_contract_snapshot("aaa111", _fresh_result(_result("status-active"), now))
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), state, gateway, now


def test_index_has_one_row_per_instance():
    client, _ = make_client([("worker-b", "running"), ("worker-a", "not running")])
    response = client.get("/")
    assert response.status_code == 200
    body = response.text
    # The name also appears in the row's drawer hx-get/hx-push-url, so count
    # the rendered name cells instead of raw occurrences.
    assert body.count('<div class="inst-name">worker-a</div>') == 1
    assert body.count('<div class="inst-name">worker-b</div>') == 1
    assert "running" in body
    assert "not running" in body


def test_fleet_partial_matches_index_rows():
    client, _ = make_client([("worker-a", "running")])
    partial = client.get("/fleet")
    assert partial.status_code == 200
    assert "worker-a" in partial.text
    assert "<table" in partial.text


def test_table_has_reach_and_headline_columns():
    client, _, _, _ = make_live_client()
    body = client.get("/").text
    assert "<th>Reach</th>" in body
    assert "<th>Status headline</th>" in body
    assert "live" in body
    assert "Working on #42" in body
    assert "not running" in body
    assert "Not running" in body
    # Role-label-only row without a contract label: never polled, with the
    # spec sentence as its headline.
    assert "unreachable" in body
    assert "no contract label" in body


def test_failed_poll_keeps_snapshot_age_visible():
    # Cycles run on the wall clock so the handlers (which render age with
    # the wall clock) show a fresh age. Exact ages are pinned through
    # FleetState.snapshot(now=...) in the collector tests.
    client, state, gateway, _ = make_live_client()
    gateway.set_contract_error("aaa111", GatewayError("no socket"))
    asyncio.run(run_cycle(state, gateway, now=time.time()))
    aged = client.get("/").text
    assert "unreachable" in aged
    assert "no socket" in aged
    match = re.search(r"(\d+) s ago", aged)
    assert match is not None
    assert int(match.group(1)) <= 5
    assert client.get("/fleet").status_code == 200


def test_discovery_failure_banner_with_reason():
    client, _ = make_client([("worker-a", "running")], error="docker CLI not found")
    for path in ("/", "/fleet"):
        response = client.get(path)
        assert response.status_code == 200
        assert "Discovery failed" in response.text
        assert "docker CLI not found" in response.text
    # All-or-nothing: the previous rows stay visible under the banner.
    assert "worker-a" in client.get("/").text


def test_removed_container_disappears():
    client, state = make_client([("gone", "running")])
    assert "gone" in client.get("/").text
    asyncio.run(run_cycle(state, FakeGateway([]), now=1010.0))
    assert "gone" not in client.get("/").text


def test_handlers_never_reach_gateway():
    class ExplodingGateway:
        async def list_instances(self):
            raise AssertionError("request path reached the gateway")

    state = FleetState()
    app = create_app(
        state=state, settings=Settings(), gateway=ExplodingGateway(), start_poller=False
    )
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/").status_code == 200
    assert client.get("/fleet").status_code == 200


def test_htmx_vendored_no_cdn():
    client, _ = make_client()
    body = client.get("/").text
    assert "/static/htmx.min.js" in body
    assert "cdn" not in body.lower()
    static = client.get("/static/htmx.min.js")
    assert static.status_code == 200
    assert len(static.content) > 1000


def test_static_files_revalidate_on_every_load():
    client, _ = make_client()
    static = client.get("/static/style.css")
    assert static.headers["cache-control"] == "no-cache"
    etag = static.headers["etag"]
    again = client.get("/static/style.css", headers={"if-none-match": etag})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "no-cache"


def test_templates_are_server_rendered():
    client, _ = make_client([("worker-a", "running")])
    body = client.get("/").text
    assert "<table" in body
    assert "worker-a" in body  # present without running client JS


@pytest.mark.parametrize(
    "host", ["localhost", "localhost:8000", "127.0.0.1", "127.0.0.1:8000"]
)
def test_allowed_hosts(host):
    assert host_allowed(host) is True
    assert ALLOWED_HOSTS == {"localhost", "127.0.0.1"}
    client, _ = make_client()
    assert client.get("/", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    ["evil.example", "evil.example:8000", "testserver", "0.0.0.0:8000", "[::1]:8000"],
)
def test_rejected_hosts(host):
    assert host_allowed(host) is False
    client, _ = make_client()
    assert client.get("/", headers={"host": host}).status_code == 403


@pytest.mark.parametrize(
    "host", ["raspberrypi", "raspberrypi:8000", "192.168.1.50", "192.168.1.50:8000"]
)
def test_configured_hosts_accepted_with_port(host):
    extra = frozenset({"raspberrypi", "192.168.1.50"})
    assert host_allowed(host, extra) is True


@pytest.mark.parametrize(
    "host", ["evil.example", "evil.example:8000", "other-pi", "10.9.9.9:8000"]
)
def test_unconfigured_hosts_rejected_with_allow_list(host):
    assert host_allowed(host, frozenset({"raspberrypi", "192.168.1.50"})) is False


def test_wildcard_never_matches():
    assert host_allowed("evil.example", frozenset({"*"})) is False
    assert host_allowed("anything", frozenset({"*"})) is False


def test_configured_hosts_pass_middleware():
    from agent_dashboard.config import Settings

    state = FleetState()
    app = create_app(
        state=state,
        settings=Settings(
            poll_interval=5.0, allowed_hosts=frozenset({"raspberrypi", "192.168.1.50"})
        ),
        gateway=FakeGateway(),
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/", headers={"host": "raspberrypi"}).status_code == 200
    assert client.get("/", headers={"host": "192.168.1.50:8000"}).status_code == 200
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/", headers={"host": "evil.example:8000"}).status_code == 403


def test_default_middleware_still_rejects_lan_host():
    client, _ = make_client()
    assert client.get("/", headers={"host": "raspberrypi"}).status_code == 403
    assert client.get("/", headers={"host": "192.168.1.50:8000"}).status_code == 403


def test_background_poller_runs_discovery():
    import time

    gateway = FakeGateway([_contract_instance("auto", "aaa111")])
    gateway.set_contract_snapshot("aaa111", _result("status-idle"))
    state = FleetState()
    app = create_app(
        state=state, settings=Settings(poll_interval=2.0), gateway=gateway, start_poller=True
    )
    with TestClient(app, base_url="http://localhost") as client:
        deadline = time.time() + 5
        while gateway.list_calls == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert gateway.list_calls >= 1
        body = client.get("/").text
    rows, error = asyncio.run(state.snapshot())
    assert error is None
    assert [r.name for r in rows] == ["auto"]
    assert [r.reach for r in rows] == ["live"]
    assert "auto" in body


def test_no_cors_headers():
    client, _ = make_client()
    response = client.get("/", headers={"host": "localhost", "Origin": "https://x.test"})
    assert "access-control-allow-origin" not in response.headers


def test_fleet_table_shows_every_prototype_column():
    client, _, _ = make_fleet_client({"work": _result("status-active-1-1")})
    body = client.get("/").text
    for header in (
        "Instance",
        "Status headline",
        "Reach",
        "Intake",
        "Attempt",
        "Budget",
        "Main context",
        "Turns",
        "Cache hit rate",
        "Errors",
    ):
        assert f"<th>{header}</th>" in body
    assert "example-owner/example-repo" in body
    assert "Working on #42 · run_step" in body
    assert "open" in body  # intake
    assert "#42 · run_step" in body  # attempt cell
    assert "256,221 / 2,000,000" in body  # budget used / hard ceiling
    assert "budget-fill" in body and "budget-bar" in body
    assert "hatched" in body  # estimated budget
    assert "98,234" in body  # main context
    assert "90%" in body  # cache hit rate
    assert "unavailable" in body  # turns have no figure here
    assert "n/a" in body  # consecutive errors are never figures


def test_rows_are_ordered_by_attention_rank():
    now = time.time()
    state = FleetState()
    gateway = FakeGateway(
        [
            _contract_instance("down", "ddd444", "exited"),
            _contract_instance("unreach", "bbb222"),
            _contract_instance("rec", "ccc333"),
            _contract_instance("work", "eee555"),
            _contract_instance("idle", "fff666"),
            _contract_instance("attn", "aaa111"),
        ]
    )
    gateway.set_contract_error("bbb222", GatewayError("no socket"))
    gateway.set_contract_snapshot("ccc333", _fresh_result(_result("status-recovering"), now))
    gateway.set_contract_snapshot("eee555", _fresh_result(_result("status-active"), now))
    gateway.set_contract_snapshot("fff666", _fresh_result(_result("status-idle"), now))
    attention = _fresh_result(_result("status-idle"), now)
    attention["last_finished"]["attention_required"] = True
    gateway.set_contract_snapshot("aaa111", attention)
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    body = TestClient(app, base_url="http://localhost").get("/").text
    names = ("attn", "unreach", "rec", "work", "idle", "down")
    positions = [body.index(f'<div class="inst-name">{name}</div>') for name in names]
    assert positions == sorted(positions)
    assert "Needs operator" in body
    assert "Recovering" in body
    assert "Working on #42" in body
    assert "Idle" in body


def test_stale_control_cells_are_marked():
    now = time.time()
    # The November fixture is stale against the wall clock, so it must reach
    # the gateway without the clock-stamping make_fleet_client applies.
    stale_state = FleetState()
    stale_gateway = FakeGateway([_contract_instance("work", "aaa111")])
    stale_gateway.set_contract_snapshot("aaa111", _result("status-active"))
    asyncio.run(run_cycle(stale_state, stale_gateway, max_concurrent_execs=4, now=now))
    stale_app = create_app(
        state=stale_state,
        settings=Settings(poll_interval=5.0),
        gateway=stale_gateway,
        start_poller=False,
    )
    body = TestClient(stale_app, base_url="http://localhost").get("/").text
    # The headline names the oldest stale section.
    assert "(data stale since" in body
    assert "Working on #42" in body

    fresh_state = FleetState()
    fresh_gateway = FakeGateway([_contract_instance("work", "aaa111")])
    fresh_gateway.set_contract_snapshot(
        "aaa111", _fresh_result(_result("status-active"), now)
    )
    asyncio.run(run_cycle(fresh_state, fresh_gateway, max_concurrent_execs=4, now=now))
    fresh_app = create_app(
        state=fresh_state,
        settings=Settings(poll_interval=5.0),
        gateway=fresh_gateway,
        start_poller=False,
    )
    fresh_body = TestClient(fresh_app, base_url="http://localhost").get("/").text
    assert "(data stale since" not in fresh_body
    assert "Working on #42" in fresh_body


def test_contract_mismatch_row_uses_stable_fields_only():
    now = time.time()
    state = FleetState()
    gateway = FakeGateway([_contract_instance("work", "aaa111")])
    stdout, returncode = _reply("contract-mismatch")
    gateway.set_contract_status("aaa111", stdout, returncode)
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    body = TestClient(app, base_url="http://localhost").get("/").text
    assert "Contract mismatch" in body
    assert "[1]" in body
    assert "unsupported" in body
    assert "coding-agent" in body
    assert "n/a" in body  # figures beyond the stable fields stay hidden


def test_no_public_json_api():
    client, _ = make_client()
    paths = {route.path for route in client.app.routes if hasattr(route, "path")}
    assert not any(path.startswith("/api") for path in paths)
    assert {"/", "/fleet", "/stream"} <= paths


def test_index_has_lazy_overview_slot_and_reads_no_histories():
    now = time.time()
    state = FleetState()
    gateway = FakeGateway([_contract_instance("work", "aaa111")])
    gateway.set_contract_snapshot(
        "aaa111", _fresh_result(_result("status-active"), now)
    )
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    gateway.contract_calls.clear()
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    body = TestClient(app, base_url="http://localhost").get("/").text
    # The panel is an empty slot that fetches /overview once visible.
    assert 'id="overview-slot"' in body
    assert 'hx-get="/overview"' in body
    assert 'hx-trigger="intersect once"' in body
    assert "overview-charts" not in body
    assert gateway.contract_calls == []


def test_running_row_has_only_logs_link():
    client, _, _ = make_fleet_client({"work": _result("status-active")})
    body = client.get("/").text
    assert 'href="/instances/work/history"' in body
    # The Live button is gone: rows open the drawer, which links the logs.
    assert "Live #" not in body
    assert ">Live<" not in body
    # Neither button opens the drawer: the row's hx-get must not fire.
    assert body.count('onclick="event.stopPropagation()"') >= 1
    # The row itself still opens the drawer.
    assert 'hx-get="/instances/work"' in body


def test_idle_row_has_only_logs_link():
    client, _, _ = make_fleet_client(
        {"idle": _result("status-idle")}
    )
    body = client.get("/").text
    assert 'href="/instances/idle/history"' in body
    assert "Live #" not in body


def test_stopped_instances_live_inside_the_single_matrix():
    client, _ = make_client([("up", "running"), ("down", "not running")])
    body = client.get("/").text
    assert '<details class="not-running"' not in body
    assert "Not running (" not in body
    # One table holds both rows; the stopped row is hidden until Offline units.
    assert body.count('<table class="fleet">') == 1
    assert '<div class="inst-name">up</div>' in body
    assert '<div class="inst-name">down</div>' in body
    assert 'data-vc-offline="1"' in body
    assert 'href="/instances/up/history"' in body
    # Stopped rows have no log button: their row-actions read n/a.
    assert 'href="/instances/down/history"' not in body
    assert "row-actions" in body
    # Stopped rows still open the drawer and keep their stripe.
    assert 'hx-get="/instances/down"' in body
    assert "stripe-offline" in body
    # Telemetry cells read as n/a, never as figures.
    assert body.count('<span class="hint">n/a</span>') >= 1


def test_no_not_running_section_without_stopped_instances():
    client, _ = make_client([("up", "running")])
    body = client.get("/").text
    assert '<details class="not-running"' not in body
    assert "Not running (" not in body


def test_fleet_script_filters_in_page_memory_only():
    client, _ = make_client([("up", "running"), ("down", "not running")])
    body = client.get("/").text
    assert 'src="/static/fleet.js"' in body
    script = client.get("/static/fleet.js")
    assert script.status_code == 200
    assert "toggleVcFilter" in script.text
    assert "htmx:afterSwap" in script.text
    assert "localStorage" not in script.text
    assert "sessionStorage" not in script.text


def test_empty_fleet_message_without_details():
    client, _ = make_client([])
    body = client.get("/").text
    assert "No managed instances found." in body
    assert '<details class="not-running"' not in body
    assert '<table class="fleet">' not in body


def test_empty_fleet_drawer_is_204():
    client, _ = make_client([])
    assert client.get("/instances/nope").status_code == 204


def test_noted_rows_render_reasons_and_are_never_polled():
    now = time.time()
    state = FleetState()
    gateway = FakeGateway(
        [
            ManagedInstance(
                "c-bad", "bbb222", "running", note="invalid instance name 'Bad Name!'"
            ),
            ManagedInstance(
                "web-1",
                "aaa111",
                "running",
                path=CONTRACT_PATH,
                instance="web-1",
                exec_user="agent",
                note="duplicated instance address 'web-1'",
                duplicate=True,
            ),
            ManagedInstance(
                "c-bad-2",
                "ccc333",
                "running",
                path=CONTRACT_PATH,
                instance="c-bad-2",
                exec_user="agent",
                note="duplicated instance address 'web-1'",
                duplicate=True,
            ),
        ]
    )
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    assert gateway.contract_calls == []
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    body = TestClient(app, base_url="http://localhost").get("/").text
    assert "invalid instance name" in body
    assert body.count("duplicated instance address") >= 2
