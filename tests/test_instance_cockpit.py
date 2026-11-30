"""Instance Cockpit: the fleet rail beside the inline drawer (contract-only).

Selecting a managed instance switches the workspace from the Fleet Matrix
to the Instance Cockpit: the matrix hides, the Fleet units rail shows on
the left and the instance details render inline beside it. Leaving takes
an explicit action (back/close button, Escape, or Back/Forward).

Every instance here is contract-native: running rows poll ``agentctl
status`` through :meth:`FakeGateway.set_contract_snapshot`, stopped rows
read the Offline snapshot, and role-only rows (no contract label) are
never polled.
"""

import asyncio
import copy
import json
import re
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
    ManagedInstance,
)
from agent_dashboard.presentation import RANK_IDLE, RANK_LABELS, attention_rank_title

WORK_CID = "aaa111"
DOWN_CID = "bbb222"
DOWN_IMAGE = "sha256:" + "ab" * 32


def _result(name):
    """The ``result`` of a pinned package ``status`` fixture."""
    from agent_operator_contract import documents

    return json.loads(documents.load_fixture(name)["stdout"])["result"]


def _contract_instance(name="work", cid=WORK_CID, state="running"):
    return ManagedInstance(
        name,
        cid,
        state,
        path=CONTRACT_PATH,
        instance=name,
        exec_user="agent",
        backend="coding-agent",
    )


def make_cockpit_client():
    """One active plus one halted-stopped contract instance."""
    from agent_dashboard.gateway import OfflineInspect, OfflineMount

    now = time.time()
    state = FleetState()
    gateway = FakeGateway(
        [
            _contract_instance("work", WORK_CID, "running"),
            _contract_instance("down", DOWN_CID, "exited"),
        ]
    )
    gateway.set_contract_snapshot(WORK_CID, copy.deepcopy(_result("status-active")))
    gateway.set_inspect(
        DOWN_CID,
        OfflineInspect(
            running=False,
            finished_at="2026-11-06T09:58:12.123456789Z",
            image=DOWN_IMAGE,
            mounts=(OfflineMount("data-vol", "/data"),),
        ),
    )
    gateway.set_offline_snapshot(DOWN_IMAGE, copy.deepcopy(_result("offline-status-halted")))
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), state, gateway


def rail_items(body):
    return re.findall(r'class="vc-rail-item[^"]*"', body)


def test_fleet_renders_rail_and_matrix_pane():
    client, _, _ = make_cockpit_client()
    for path in ("/", "/partials/fleet"):
        body = client.get(path).text
        assert 'class="vc-rail"' in body
        assert 'class="vc-matrix-pane"' in body
        assert '<table class="fleet">' in body


def test_fleet_partial_alias_matches_fleet():
    client, _, _ = make_cockpit_client()
    assert client.get("/fleet").status_code == 200
    assert client.get("/partials/fleet").status_code == 200
    assert "vc-rail" in client.get("/fleet").text
    assert "vc-rail" in client.get("/partials/fleet").text


def test_rail_lists_running_and_stopped_with_stripes():
    client, _, _ = make_cockpit_client()
    for path in ("/", "/partials/fleet"):
        body = client.get(path).text
        # Both units appear in the rail with their matrix rank stripes.
        assert '<span class="vc-rail-name">work</span>' in body
        assert '<span class="vc-rail-name">down</span>' in body
        items = rail_items(body)
        assert len(items) == 2
        assert any("stripe-" in item for item in items)
        assert "stripe-offline" in body
        # Running item shows rank tag, repository, attempt, Reach pill, headline.
        assert "vc-rail-rank" in body
        assert "vc-rail-repo" in body
        assert "vc-rail-attempt" in body
        assert "pill-" in body
        assert "vc-rail-headline" in body
        assert "Working on #42" in body
        assert "Halted (credential-failure)" in body
        # Stopped item is not running.
        assert "not running" in body.lower()
        # Every rail item switches the cockpit like a matrix row.
        assert body.count('hx-target="#drawer-holder"') >= 2
        assert body.count('hx-push-url="/?instance=') >= 2
        assert 'data-instance="work"' in body
        assert 'data-instance="down"' in body


def test_fleet_scroll_keys_are_rail_and_running():
    import re as _re

    client, _, _ = make_cockpit_client()
    for path in ("/", "/partials/fleet"):
        body = client.get(path).text
        keys = sorted(_re.findall(r'data-scroll-key="([^"]+)"', body))
        assert keys == ["fleet-rail", "fleet-running"]


def test_index_opens_cockpit_with_selected_rail_item():
    client, _, _ = make_cockpit_client()
    body = client.get("/?instance=work").text
    # The drawer renders inside the holder.
    holder = body.partition('id="drawer-holder"')[2]
    assert 'id="drawer"' in holder
    assert "Unit cockpit // example-owner/example-repo" in holder
    # The rail marks the inspected instance as selected.
    work_tag = None
    for tag in re.findall(r'<button[^>]*class="vc-rail-item[^"]*"[^>]*>', body):
        if 'hx-get="/instances/work"' in tag:
            work_tag = tag
    assert work_tag is not None
    assert "is-selected" in work_tag
    assert 'aria-current="true"' in work_tag or "aria-current" in body
    # The stopped unit is not selected.
    for tag in re.findall(r'<button[^>]*class="vc-rail-item[^"]*"[^>]*>', body):
        if 'hx-get="/instances/down"' in tag:
            assert "is-selected" not in tag


def test_unknown_instance_renders_gone_drawer():
    client, _, _ = make_cockpit_client()
    body = client.get("/?instance=nope").text
    assert '<aside id="drawer" class="drawer" data-scroll-key="drawer"' in body
    assert "gone" in body.lower()


def test_drawer_has_explicit_dismissal_controls():
    client, _, _ = make_cockpit_client()
    body = client.get("/instances/work").text
    assert "← Fleet Matrix" in body
    assert body.count("closeDrawer()") >= 2
    assert "drawer-back" in body
    assert "drawer-close" in body


def test_rail_header_has_matrix_button():
    client, _, _ = make_cockpit_client()
    for path in ("/", "/partials/fleet"):
        body = client.get(path).text
        assert "⊞ Matrix" in body
        assert "vc-rail-matrix" in body
        # The header button closes the cockpit.
        head = body.partition("vc-rail-head")[2].partition("</div>")[0]
        assert "closeDrawer()" in head


def test_drawer_static_asset_rules():
    client, _, _ = make_cockpit_client()
    text = client.get("/static/drawer.js").text
    assert "function closeDrawer()" in text
    assert "Escape" in text
    assert "popstate" in text
    assert 'document.addEventListener("click"' not in text


def test_cockpit_style_rules():
    client, _, _ = make_cockpit_client()
    css = client.get("/static/style.css").text
    assert "#live:has(#drawer)" in css
    assert "#live:not(:has(#drawer))" in css
    assert "grid-template-columns: 280px minmax(0, 1fr)" in css
    drawer_block = css.partition(".drawer {")[2].partition("}")[0]
    assert "fixed" not in drawer_block
    # Rail show/hide rules keyed on the drawer.
    assert "#live:not(:has(#drawer)) .vc-rail" in css
    assert "#live:has(#drawer) .vc-matrix-pane" in css
    # No literal colours in cockpit rules.
    import re as _re

    cockpit_rules = "\n".join(
        line
        for line in css.splitlines()
        if (".vc-rail" in line or ".vc-matrix" in line or "stripe-" in line)
        and "--vc-stripe-" not in line
    )
    assert cockpit_rules
    assert _re.search(r"#[0-9a-fA-F]{3,8}\b", cockpit_rules) is None
    assert "rgb(" not in cockpit_rules


def make_cockpit_client_for(fixture_name):
    """A cockpit client with one running instance on the given contract fixture."""
    return make_cockpit_client_for_snapshot(copy.deepcopy(_result(fixture_name)))


def cockpit_columns(body):
    """The three cockpit column bodies in document order."""
    import re as _re

    parts = _re.split(r'data-col="(control|telemetry|history)"', body)
    cols = {}
    for marker, chunk in zip(parts[1::2], parts[2::2]):
        cols[marker] = chunk
    assert list(cols) == ["control", "telemetry", "history"]
    return cols


def test_cockpit_drawer_root_carries_instance():
    client, _, _ = make_cockpit_client()
    body = client.get("/instances/work").text
    assert '<aside id="drawer" class="drawer" data-scroll-key="drawer" data-instance="work"' in body
    assert body.count('id="drawer"') == 1
    assert body.count('class="drawer-inner"') == 1


def make_live_cockpit_client():
    """A cockpit client whose active attempt feeds the Activity widget.

    The contract path has no ``Live #`` link: the active attempt renders the
    Activity slot (``hx-get=.../activity``) plus the attempt's figures, and
    the header links to Attempt history instead.
    """
    return make_cockpit_client_for("status-active")


def test_cockpit_header_bar():
    client = make_live_cockpit_client()
    body = client.get("/instances/work").text
    head = body.partition("drawer-head")[2].partition("vc-cockpit-grid")[0]
    # Instance name, repository, Reach pill and status headline.
    assert '<h2 class="drawer-title">work</h2>' in head
    assert "example-owner/example-repo" in head
    assert "pill-" in head
    assert "Working on #42" in head
    # Logs link to Attempt history; the contract path has no Live link.
    assert 'href="/instances/work/history"' in head
    assert ">Logs<" in head
    assert "Live #" not in head
    # Explicit dismissal controls.
    assert "← Fleet Matrix" in head
    assert "drawer-close" in head


def test_cockpit_grid_has_three_columns_in_order():
    client, _, _ = make_cockpit_client()
    body = client.get("/instances/work").text
    assert 'class="vc-cockpit-grid"' in body
    grid = body.partition('class="vc-cockpit-grid"')[2]
    assert grid.index('data-col="control"') < grid.index('data-col="telemetry"')
    assert grid.index('data-col="telemetry"') < grid.index('data-col="history"')


def test_cockpit_control_column_contents():
    from agent_dashboard.control import control_slug

    client, _, _ = make_cockpit_client()
    body = client.get("/instances/work").text
    cols = cockpit_columns(body)
    control = cols["control"]
    # The Control console slot keeps its stable ID, hx-preserve and the
    # filtered sse:fleet trigger with out-of-band feedback.
    slug = control_slug("work")
    assert f'id="control-console-{slug}"' in control
    assert "hx-preserve" in control
    assert "sse:fleet" in control
    assert f'id="ctl-feedback-{slug}"' in control
    assert f'id="ctl-body-{slug}"' in control
    assert "/instances/work/control" in control
    # Identity & Intake facts.
    assert "example-owner/example-repo" in control
    assert "0.9.0" in control
    assert "active" in control
    assert "coding-agent" in control
    assert "none" in control  # stop plan idle text
    # Active attempt (not a recovery hold here).
    assert "Active attempt" in control
    assert "#42" in control
    assert "Add CSV export" in control
    assert "run_step" in control
    assert "2026-11-06T08:50:00Z" in control
    # Last finished attempt.
    assert "Last finished attempt" in control
    assert "#41" in control
    assert "Delivered" in control
    assert "#77" in control
    # The command log lives in the console fragment the slot loads.
    assert "/instances/work/control" in control
    commands = client.get("/instances/work/control").text
    assert "ctl-composer" in commands
    assert "Commands (last 10 from telemetry)" in commands


def test_cockpit_recovery_hold_replaces_active_attempt():
    client = make_cockpit_client_for("status-recovering")
    body = client.get("/instances/work").text
    cols = cockpit_columns(body)
    control = cols["control"]
    assert "Recovering" in body
    # No current attempt on a recovering instance: the slot reads none.
    assert "Active attempt" in control
    assert "<dd>none</dd>" in control
    # The last finished attempt stays visible.
    assert "#41" in control
    assert "Delivered" in control


def test_cockpit_telemetry_column_contents():
    client = make_live_cockpit_client()
    body = client.get("/instances/work").text
    cols = cockpit_columns(body)
    telemetry = cols["telemetry"]
    # The Activity container keeps its ID, hx-preserve and scroll keys.
    assert 'id="activity-work"' in telemetry
    assert "hx-preserve" in telemetry
    assert 'data-activity-group="activity"' in telemetry
    assert "activity-sum" in telemetry
    assert 'data-scroll-key="activity-body"' in telemetry
    assert 'hx-get="/instances/work/activity"' in telemetry
    # Current attempt figures from the contract snapshot.
    assert "budget-bar" in telemetry
    assert "412,530" in telemetry
    assert "1,834,221" in telemetry
    assert "2,000,000" in telemetry
    assert "enforced" in telemetry
    assert "$3.41" in telemetry
    assert "$20.00" in telemetry
    assert "1,325 s" in telemetry
    assert "7,200 s" in telemetry
    assert "118" in telemetry  # tool calls
    # The snapshot reports no soft threshold, cache hit rate, handoff or
    # per-origin spend: those cells read unknown, never zero.
    assert "figure-unknown" in telemetry
    assert "unknown" in telemetry
    assert "not applicable" in telemetry
    assert "Sub-agents" in telemetry
    # Legacy telemetry has no contract counterpart.
    assert "640,000" not in telemetry
    assert "Consecutive errors" not in telemetry
    assert "Handoff status" not in telemetry
    assert "sub-a1" not in telemetry


def test_cockpit_history_column_contents():
    client, _, _ = make_cockpit_client()
    body = client.get("/instances/work").text
    cols = cockpit_columns(body)
    history = cols["history"]
    # The stats slot keeps its ID, hx-preserve and load-once trigger.
    assert 'id="stats-work"' in history
    assert "hx-preserve" in history
    assert "/instances/work/stats" in history
    assert 'hx-trigger="load"' in history
    # Recent events with their timestamps.
    assert "Recent events" in history
    assert "claim_opened" in history
    assert "08:50:00" in history
    assert "Attempt history" in history


def test_cockpit_idle_drawer_keeps_facts_without_live_links():
    client = make_cockpit_client_for("status-idle")
    body = client.get("/instances/work").text
    cols = cockpit_columns(body)
    assert "No attempt in progress." in cols["telemetry"]
    assert "No attempt in progress." in cols["history"] or "Delivered" in cols["control"]
    # The last finished attempt stays visible.
    assert "#41" in cols["control"]
    assert "Delivered" in cols["control"]
    # History link stays; the contract path never renders a Live link.
    assert 'href="/instances/work/history"' in body
    assert "Live #" not in body
    assert 'hx-get="/instances/work/activity"' not in body


def test_cockpit_idle_drawer_keeps_every_module_number():
    client = make_cockpit_client_for("status-idle")
    body = client.get("/instances/work").text
    titles = re.findall(r"<h3[^>]*>(\d\d // [^<]+)</h3>", body)
    assert [t.partition(" //")[0] for t in titles] == ["01", "02", "03", "04", "05", "06"]
    # The idle Activity slot is a static placeholder: no polling and no
    # hx-preserve id that would pin it once an attempt starts.
    assert "No attempt in progress." in body
    assert 'id="activity-work"' not in body
    assert 'hx-get="/instances/work/activity"' not in body


def make_cockpit_client_for_snapshot(snap):
    """A cockpit client with one running instance on an explicit result dict."""
    now = time.time()
    state = FleetState()
    gateway = FakeGateway([_contract_instance("work", WORK_CID, "running")])
    gateway.set_contract_snapshot(WORK_CID, copy.deepcopy(snap))
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost")


def test_cockpit_reduced_fragments_keep_drawer_root():
    from agent_operator_contract import documents

    client = make_cockpit_client_for("status-active")
    gateway_mismatch = FakeGateway([_contract_instance("work", WORK_CID, "running")])
    fixture = documents.load_fixture("contract-mismatch")
    gateway_mismatch.set_contract_status(WORK_CID, fixture["stdout"].encode(), fixture["exit_code"])
    now = time.time()
    mismatch_state = FleetState()
    asyncio.run(run_cycle(mismatch_state, gateway_mismatch, max_concurrent_execs=4, now=now))
    mismatch_app = create_app(
        state=mismatch_state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway_mismatch,
        start_poller=False,
    )
    unsupported = TestClient(mismatch_app, base_url="http://localhost").get("/instances/work").text
    assert (
        '<aside id="drawer" class="drawer" data-scroll-key="drawer" data-instance="work"'
        in unsupported
    )
    assert "Contract mismatch" in unsupported
    assert "closeDrawer()" in unsupported
    gone = client.get("/instances/nope").text
    assert '<aside id="drawer" class="drawer" data-scroll-key="drawer" data-instance="nope"' in gone
    assert "gone" in gone.lower()
    assert gone.count("closeDrawer()") >= 2


def test_cockpit_grid_style_rules():
    client, _, _ = make_cockpit_client()
    css = client.get("/static/style.css").text
    assert "repeat(3, minmax(0, 1fr))" in css
    assert "1360px" in css
    assert "1049px" in css
    # The cockpit no longer relies on auto-fit: two explicit tracks.
    assert "repeat(auto-fit, minmax(22rem, 1fr))" not in css
    assert "repeat(2, minmax(0, 1fr))" in css
    assert "vc-cockpit-grid" in css
    # Two-track placement: the telemetry column spans both rows on the
    # right, the history column sits under the control column, and the
    # spanning column's extra height goes to row 2.
    assert "grid-template-rows: auto 1fr" in css
    assert "grid-row: 1 / span 2" in css
    assert "grid-column: 2" in css
    assert "grid-column: 1" in css
    assert "grid-row: 2" in css
    # Columns shrink instead of pushing the page sideways.
    assert "minmax(0, 1fr)" in css
    assert ".vc-cockpit-col { min-width: 0;" in css
    # No literal colours in cockpit rules.
    import re as _re

    cockpit_rules = "\n".join(
        line for line in css.splitlines() if "vc-cockpit" in line or "cockpit" in line
    )
    assert cockpit_rules
    assert _re.search(r"#[0-9a-fA-F]{3,8}\b", cockpit_rules) is None
    assert "rgb(" not in cockpit_rules


def test_rail_head_counts_and_offline_group():
    client, _, gateway = make_cockpit_client()
    # Only the running contract row is polled; the stopped row reads offline.
    assert gateway.contract_calls == [(WORK_CID, "agent")]
    for path in ("/", "/partials/fleet"):
        body = client.get(path).text
        head = body.partition("vc-rail-head")[2].partition("</div>")[0]
        assert "Fleet units (1 on · 1 off)" in head
        stopped = body.partition('<details class="vc-rail-stopped" open')[2]
        assert "<summary>Offline units (1)</summary>" in stopped
        assert 'data-instance="down"' in stopped.partition("</details>")[0]
        assert (
            '<span class="vc-rail-rank" title="Attention rank 0: needs operator'
            ' (lower needs the operator sooner)">OFF</span>'
        ) in body


def test_rail_rank_tag_explains_the_attention_rank():
    """The rank tag's tooltip names the rank and what it means."""
    client, _, _ = make_cockpit_client()
    body = client.get("/partials/fleet").text
    tags = re.findall(r'<span class="vc-rail-rank" title="([^"]+)">([^<]+)</span>', body)
    by_text = {text: title for title, text in tags}
    running = [text for text in by_text if text.startswith("R")]
    assert running
    for text in running:
        assert by_text[text].startswith(f"Attention rank {text[1:]}: ")
    assert by_text["OFF"].startswith("Attention rank 0: needs operator")


def test_attention_rank_title_covers_every_rank():
    for rank, label in RANK_LABELS.items():
        assert attention_rank_title(rank) == (
            f"Attention rank {rank}: {label} (lower needs the operator sooner)"
        )
    assert attention_rank_title(RANK_IDLE).startswith("Attention rank 6: idle")
    assert "unknown" in attention_rank_title(99)


def test_cockpit_modules_are_numbered_cards_in_order():
    client = make_live_cockpit_client()
    body = client.get("/instances/work").text
    titles = re.findall(r"<h3[^>]*>(\d\d // [^<]+)</h3>", body)
    assert titles == [
        "01 // Control console",
        "02 // Identity &amp; last attempt",
        "03 // Activity",
        "04 // Current attempt",
        "05 // Attempt statistics",
        "06 // Recent events",
    ]
    assert body.count('class="vc-module-body"') == 5
    head = body.partition('class="drawer-head"')[2].partition("vc-cockpit-grid")[0]
    assert '<span class="vc-hl-label">Status headline</span>' in head
    assert "Unit cockpit // example-owner/example-repo" in head


def test_unsupported_row_never_polls_and_headline_names_labels():
    """A role-only row keeps its headline and is never polled (contract-path mirror)."""
    now = time.time()
    state = FleetState()
    gateway = FakeGateway(
        [
            _contract_instance("work", WORK_CID, "running"),
            ManagedInstance(
                "legacy",
                "ccc333",
                "running",
                note=UNSUPPORTED_NO_CONTRACT_LABEL,
            ),
        ]
    )
    gateway.set_contract_snapshot(WORK_CID, copy.deepcopy(_result("status-active")))
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=now))
    assert gateway.contract_calls == [(WORK_CID, "agent")]
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    body = client.get("/").text
    assert "Unreachable: no contract label" in body
    assert "add the agent-operator discovery labels" in body
