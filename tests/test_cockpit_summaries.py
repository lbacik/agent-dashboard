"""Cockpit module bar summaries (issue #235).

Every numbered cockpit module carries a live one-line summary in its bar,
visible only when the module is collapsed (CSS hides it in an open module,
no JS). Text comes from framework-free view models in
``cockpit_summaries``; templates only render the strings, on both the legacy
and contract paths.
"""

from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace

from fake_gateway import FakeGateway
from fastapi.testclient import TestClient
from test_web import fresh_snapshot, load_snapshot, make_fleet_client

from agent_dashboard import cockpit_summaries as sums
from agent_dashboard.app import create_app
from agent_dashboard.config import Settings
from agent_dashboard.control import control_slug
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import ManagedInstance


def _ns(**kwargs):
    return SimpleNamespace(**kwargs)


# --- 01 Control console ------------------------------------------------------


def test_control_summary_unavailable_wins_over_commands():
    assert (
        sums.control_console_summary(
            unavailable="viewer role",
            commands_summary="3 commands · latest #12 Stop (acknowledged)",
        )
        == "Controls unavailable: viewer role"
    )


def test_control_summary_commands_and_stale():
    assert sums.control_console_summary(
        unavailable=None, commands_summary="0 commands"
    ) == "0 commands"
    assert (
        sums.control_console_summary(
            unavailable=None,
            commands_summary="3 commands · latest #12 Stop (acknowledged)",
            stale=True,
        )
        == "3 commands · latest #12 Stop (acknowledged) · stale"
    )


def test_control_summary_blank_commands_falls_back_to_zero():
    assert sums.control_console_summary(unavailable=None, commands_summary="  ") == (
        "0 commands"
    )


# --- 02 Identity & last attempt ----------------------------------------------


def test_identity_summary_running_accepting_delivered():
    assert (
        sums.identity_summary(
            state="running",
            intake="accepting",
            last_issue=57,
            last_outcome="delivered",
            last_state="present",
        )
        == "running · accepting · last #57 delivered"
    )


def test_identity_summary_needs_operator_first():
    text = sums.identity_summary(
        needs_operator=True,
        state="running",
        intake="accepting",
        last_issue=57,
        last_outcome="delivered",
        last_state="present",
    )
    assert text.startswith("needs operator · ")


def test_identity_summary_last_none_only_when_known_absent():
    assert (
        sums.identity_summary(state="running", intake="open", last_state="absent")
        == "running · open · last none"
    )
    assert "last unknown" in sums.identity_summary(
        state="running", intake="open", last_state="unknown"
    )
    assert "unknown" in sums.identity_summary(
        state=None, intake=None, last_state="unknown"
    )


def test_identity_summary_stale_and_markers():
    text = sums.identity_summary(
        state="running",
        state_stale=True,
        intake="paused",
        intake_stale=True,
        last_issue=3,
        last_outcome="complete",
        last_state="present",
    )
    assert "running (stale)" in text
    assert "paused (stale)" in text
    # Legacy missing markers normalise to unknown.
    assert "unknown" in sums.identity_summary(
        state="—", intake="n/a", last_outcome="unavailable", last_state="present"
    )


def test_legacy_identity_summary_variants():
    assert sums.legacy_identity_summary(None, state="running") == (
        "unknown · unknown · last unknown"
    )
    drawer = _ns(
        has_snapshot=True,
        recovery_present=True,
        recovery_issue=9,
        last_present=True,
        last_issue=9,
        last_outcome="complete",
        last_title="t",
        intake="accepting",
        intake_stale=False,
    )
    assert sums.legacy_identity_summary(drawer, state="halted") == (
        "needs operator · halted · accepting · last #9 complete"
    )
    idle_drawer = _ns(
        has_snapshot=True,
        recovery_present=False,
        last_present=False,
        intake="open",
        intake_stale=True,
    )
    assert "last none" in sums.legacy_identity_summary(idle_drawer, state="idle")
    assert "(stale)" in sums.legacy_identity_summary(idle_drawer, state="idle")


def test_contract_identity_summary_variants():
    assert sums.contract_identity_summary(None) == "unknown · unknown · last unknown"
    last = _ns(issue_number=57, outcome_label="delivered")
    detail = _ns(
        has_snapshot=True,
        instance_state="running",
        instance_observed=_ns(stale=False),
        intake_state="accepting",
        intake_observed=_ns(stale=True),
        last_finished=last,
        last_finished_attention=False,
    )
    text = sums.contract_identity_summary(detail)
    assert text == "running · accepting (stale) · last #57 delivered"


# --- 03 Activity -------------------------------------------------------------


def test_activity_idle_and_unavailable():
    assert sums.legacy_activity_summary(_ns(state="idle")).text == (
        sums.NO_ATTEMPT_TEXT
    )
    assert sums.legacy_activity_summary(_ns(state="other")).text == (
        "no attempt in progress"
    )
    assert sums.legacy_activity_summary(_ns(state="tool"), error="boom").text == (
        "unavailable"
    )
    assert sums.contract_activity_summary(error=None, current=None).text == (
        "no attempt in progress"
    )
    assert sums.contract_activity_summary(error="x", current=object()).text == (
        "unavailable"
    )
    # A failed fetch with no current attempt reads as unavailable, not idle.
    assert sums.contract_activity_summary(error="boom", current=None).text == (
        "unavailable"
    )


def test_activity_tool_step_model_wording():
    ev = _ns(tool="Bash")
    current = [_ns(evidence=ev)]
    summary = sums.legacy_activity_summary(
        _ns(state="tool", current=current), cur_elapsed="12s"
    )
    assert summary.lead == "Bash"
    assert summary.rest == "running 12s"
    # The plain-text fallback carries the rest; the template bolds the lead.
    assert summary.rest == "running 12s"

    stepped = sums.legacy_activity_summary(
        _ns(state="step"), since_elapsed="40s", step_label="Read"
    )
    assert stepped.lead == "Read"

    model = sums.legacy_activity_summary(_ns(state="model"), since_elapsed="40s")
    assert "model working" in model.text


def test_contract_activity_current_wording():
    current = _ns(native_phase="model_running")
    summary = sums.contract_activity_summary(
        error=None, current=current, last_activity_age="3s ago"
    )
    assert summary.lead == "model_running"
    assert "3s ago" in summary.rest


# --- 04 Current attempt ------------------------------------------------------


def test_current_summary_present_and_absent():
    assert sums.current_summary(presence="absent") == "none"
    assert sums.current_summary(presence="unknown") == "unknown"
    text = sums.current_summary(
        issue=57, budget_pct=62.5, ctx_pct=48.0, presence="present"
    )
    assert text.startswith("#57 · budget 62.5% · ctx 48%")
    flagged = sums.current_summary(
        issue=57,
        budget_pct=10,
        ctx_pct=90,
        soft_crossed=True,
        hot=True,
        estimated=True,
        stale=True,
        presence="present",
    )
    for word in ("soft crossed", "hot", "estimated", "stale"):
        assert word in flagged


def test_current_summary_unknown_inputs():
    assert "unknown" in sums.current_summary(
        issue=None, budget_pct=None, ctx_pct=None, presence="present"
    )


def test_legacy_current_summary_states():
    assert sums.legacy_current_summary(None) == "unknown"
    assert sums.legacy_current_summary(_ns(has_snapshot=False)) == "unknown"
    assert (
        sums.legacy_current_summary(_ns(has_snapshot=True, current_state="na"))
        == "none"
    )
    drawer = _ns(
        has_snapshot=True,
        current_state="active",
        issue_number=57,
        budget_used_pct=62.0,
        context_used_pct=48.0,
        soft_crossed=True,
        context_hot=False,
        budget_hatched=False,
        context_hatched=False,
    )
    text = sums.legacy_current_summary(drawer, stale=True)
    assert "soft crossed" in text and "stale" in text


def test_contract_current_summary_states():
    assert sums.contract_current_summary(None) == "unknown"
    assert (
        sums.contract_current_summary(_ns(has_snapshot=True, current=None))
        == "none"
    )
    gauge = _ns(
        budget_used_pct=62.0,
        context_used_pct=48.0,
        soft_crossed=True,
        context_hot=True,
        budget_hatched=False,
        context_hatched=True,
    )
    current = _ns(issue_number=57, gauge=gauge, freshness=_ns(stale=True))
    text = sums.contract_current_summary(
        _ns(has_snapshot=True, current=current)
    )
    for word in ("#57", "soft crossed", "hot", "estimated", "stale"):
        assert word in text


# --- 05 Attempt statistics ---------------------------------------------------


def test_stats_summary_range_counts_and_zero():
    assert sums.stats_summary(range_label="7d", shown=0) == "7d · 0 attempts"
    text = sums.stats_summary(
        range_label="last 30 days",
        shown=14,
        counts=(("delivered", 11), ("failed", 0), ("open", 3)),
    )
    assert text == "last 30 days · 14 attempts · delivered 11 · open 3"


def test_stats_summary_unavailable_capped_unreadable():
    assert sums.stats_summary(range_label="7d", error="boom") == "unavailable: boom"
    text = sums.stats_summary(
        range_label="7d", shown=20, counts=(), unreadable=2, capped=True, cap=50
    )
    assert "2 unreadable" in text
    assert "capped at 50" in text
    assert sums.stats_summary(range_label="  ", shown=3) == "unknown range · 3 attempts"
    assert sums.stats_summary(range_label="7d", shown=1) == "7d · 1 attempt"


# --- 06 Recent events --------------------------------------------------------


def test_events_summary_newest_event():
    assert sums.events_summary(state="absent") == "no recent events"
    assert sums.events_summary(state="unknown") == "unknown"
    text = sums.events_summary(
        short_time="14:02:11", level="warn", name="budget_soft_crossed",
        issue=57, state="present",
    )
    assert text == "14:02 warn budget_soft_crossed #57"
    stale = sums.events_summary(
        short_time="14:02:11", level="warn", name="x", state="present", stale=True
    )
    assert stale.endswith("· stale")
    missing = sums.events_summary(
        short_time=None, level="", name="—", state="present"
    )
    assert missing == "unknown unknown unknown"


def test_legacy_events_summary_variants():
    assert sums.legacy_events_summary(None) == "unknown"
    assert sums.legacy_events_summary(_ns(has_snapshot=False)) == "unknown"
    assert sums.legacy_events_summary(_ns(has_snapshot=True, events=[])) == (
        "no recent events"
    )
    newest = _ns(short_time="09:30:00", level="info", name="started")
    drawer = _ns(has_snapshot=True, events=[newest])
    assert sums.legacy_events_summary(drawer) == "09:30 info started"


def test_contract_events_summary_variants():
    assert sums.contract_events_summary(None) == "unknown"
    newest = _ns(short_time="09:30:00", level="info", event="started", issue=3)
    detail = _ns(has_snapshot=True, events=[newest])
    assert sums.contract_events_summary(detail) == "09:30 info started #3"


# --- Unsupported schema ------------------------------------------------------


def test_unsupported_schema_summary():
    assert sums.unsupported_schema_summary(2) == "unavailable: unsupported schema v2"


def test_loading_and_idle_constants():
    assert sums.LOADING_TEXT == "loading"
    assert sums.NO_ATTEMPT_TEXT == "no attempt in progress"


# --- Render: bar slots on both paths -----------------------------------------


def _legacy_drawer(fixture="snapshot-attempt-in-progress.json"):
    client, _, _ = make_fleet_client({"work": load_snapshot(fixture)})
    body = client.get("/instances/work").text
    assert body
    return body


def test_legacy_drawer_bars_carry_all_six_summary_slots():
    body = _legacy_drawer()
    for module_id in (
        "control-work-sum",
        "identity-work-sum",
        "activity-work-sum",
        "current-work-sum",
        "stats-work-sum",
        "events-work-sum",
    ):
        assert f'id="{module_id}"' in body, module_id
        tag = body.partition(f'id="{module_id}"')[2].partition(">")[0]
        assert "vc-module-sum" in tag, module_id
    # Async slots start at loading; the drawer-refresh modules render server-side.
    assert "control-work-sum" in body and "loading" in body
    assert "stats-work-sum" in body and "hx-preserve" in body
    # No update ever targets a <details> element: OOB spans carry the swap.
    assert body.count('hx-swap-oob="true"') == 0  # drawer renders in place


def test_legacy_drawer_control_async_slot_says_loading():
    body = _legacy_drawer()
    running = body.partition('id="control-work-sum"')[2].partition("</span>")[0]
    assert "loading" in running


def test_legacy_drawer_identity_current_events_render_server_side():
    body = _legacy_drawer()
    identity = body.partition('id="identity-work-sum"')[2].partition("</span>")[0]
    assert "loading" not in identity
    current = body.partition('id="current-work-sum"')[2].partition("</span>")[0]
    assert "#" in current or "none" in current or "unknown" in current
    events = body.partition('id="events-work-sum"')[2].partition("</span>")[0]
    assert "loading" not in events


def test_legacy_idle_drawer_activity_placeholder_keeps_idle_text():
    body = _legacy_drawer("snapshot-idle-with-last-finished.json")
    activity = body.partition('id="activity-work-sum"')[2].partition("</span>")[0]
    assert "no attempt in progress" in activity


def test_unsupported_schema_drawer_reports_the_schema_version():
    snap = load_snapshot("snapshot-attempt-in-progress.json")
    snap["schema_version"] = 2
    client, _, _ = make_fleet_client({"work": snap})
    body = client.get("/instances/work").text
    for module_id in (
        "current-work-sum",
        "control-work-sum",
        "events-work-sum",
    ):
        assert f'id="{module_id}"' in body, module_id
        slot = body.partition(f'id="{module_id}"')[2].partition("</span>")[0]
        assert "unsupported schema v2" in slot, module_id


def test_control_slug_is_injective():
    assert control_slug("a/b") != control_slug("a%b")
    assert control_slug("work") == "work"


def test_control_body_and_commands_fragments_emit_the_bar_summary_oob():
    client, _, _ = make_fleet_client(
        {"work": load_snapshot("snapshot-attempt-in-progress.json")}
    )
    body = client.get("/instances/work/control").text
    assert 'id="control-work-sum"' in body
    assert 'hx-swap-oob="true"' in body
    commands = client.get("/instances/work/control/commands").text
    assert 'id="control-work-sum"' in commands
    assert 'hx-swap-oob="true"' in commands
    assert "<details" not in commands


def test_stats_fragment_emits_the_bar_summary_oob():
    from test_drawer_stats import history_with, make_stats_client

    now = time.time()
    histories = {
        "id-work": history_with(
            now, (12, 1.0, "complete", 0.5), (13, 2.0, "complete", 0.5)
        )
    }
    client, _, _, _ = make_stats_client({"work": "running"}, histories=histories)
    fragment = client.get("/instances/work/stats").text
    assert 'id="stats-work-sum"' in fragment
    assert 'hx-swap-oob="true"' in fragment
    assert "<details" not in fragment
    # The drawer bar keeps the live text across drawer refreshes via preserve.
    drawer = client.get("/instances/work").text
    stats_tag = drawer.partition('id="stats-work-sum"')[2].partition(">")[0]
    assert "vc-module-sum" in stats_tag
    assert "hx-preserve" in stats_tag


def test_activity_fragment_emits_the_bar_summary_oob():
    from test_activity import _ev, _payload, make_activity_client

    events = [
        _ev("tool_call", "Bash [main] -> 0001_tool_call.json"),
        _ev("model_response", "-> 0002_model_response.txt (chars=3)"),
    ]
    payload = _payload(events)
    snapshot = load_snapshot("snapshot-attempt-in-progress.json")
    client, _, _ = make_activity_client(snapshot, payload)
    fragment = client.get("/instances/work/activity").text
    assert 'id="activity-work-sum"' in fragment
    assert 'hx-swap-oob="true"' in fragment
    assert "vc-module-sum" in fragment
    assert "<details" not in fragment


def test_contract_drawer_bars_carry_all_six_summary_slots():
    from test_contract_parity import _make_client

    client, _ = _make_client()
    for path, prefix in (("legacy-0", "legacy-0"), ("web-0", "web-0")):
        body = client.get(f"/instances/{path}").text
        slug = control_slug(path)
        for module_id in (
            f"control-{slug}-sum",
            f"identity-{slug}-sum",
            f"activity-{slug}-sum",
            f"current-{slug}-sum",
            f"stats-{slug}-sum",
            f"events-{slug}-sum",
        ):
            assert f'id="{module_id}"' in body, (path, module_id)


def test_summary_ids_are_unique_per_instance():
    # Names that punctuate identically ("a_b" vs "a-b") once folded to one
    # slug; percent-encoding keeps them distinct, so an out-of-band swap
    # never lands on another instance's module.
    now = time.time()
    state = FleetState()
    names = ["a_b", "a-b"]
    instances = [ManagedInstance(name, f"id-{i}", "running") for i, name in enumerate(names)]
    gateway = FakeGateway(instances)
    for i, name in enumerate(names):
        snap = fresh_snapshot(
            copy.deepcopy(load_snapshot("snapshot-attempt-in-progress.json")), now
        )
        gateway.set_snapshot(f"id-{i}", snap)
    from agent_dashboard.collector import run_cycle as _run

    asyncio.run(_run(state, gateway, max_concurrent_execs=4, now=now))

    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    first = client.get("/instances/a_b").text
    second = client.get("/instances/a-b").text
    assert 'id="control-a_b-sum"' in first
    assert 'id="control-a-b-sum"' in second
    assert "control-a-b-sum" not in first
    assert "control-a_b-sum" not in second
