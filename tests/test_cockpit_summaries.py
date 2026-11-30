"""Cockpit module bar summaries (issue #235).

Every numbered cockpit module carries a live one-line summary in its bar,
visible only when the module is collapsed (CSS hides it in an open module,
no JS). Text comes from framework-free view models in
``cockpit_summaries``; templates only render the strings, on both the legacy
and contract paths.
"""

from __future__ import annotations

from types import SimpleNamespace

from agent_dashboard import cockpit_summaries as sums
from agent_dashboard.control import control_slug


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


def test_control_slug_is_injective():
    assert control_slug("a/b") != control_slug("a%b")
    assert control_slug("work") == "work"

