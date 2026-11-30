"""View parity: a contract instance looks like a legacy one (ADR 0017).

Switching an instance from the legacy path to the contract path changes
where the dashboard reads data, never what the operator sees: the rail's
budget bar, the fleet matrix figure cells, the cockpit's numbered modules
in their columns, the Current attempt layout and the Activity widget's Now
/ Last call panes. These tests render both paths side by side and fail
when one of them drops or renames a view element the other has.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import re
import tarfile
import time
from urllib.parse import quote

import pytest
from fake_gateway import FakeGateway
from fastapi.testclient import TestClient
from test_web import fresh_snapshot, load_snapshot

from agent_dashboard.app import create_app
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import Settings
from agent_dashboard.contract_actions import ActionMember, TimelineAction
from agent_dashboard.contract_activity import (
    fetch_members,
    parse_export_members,
    read_archive_events,
    read_transcript,
)
from agent_dashboard.contract_status import read_contract_snapshot
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    CONTRACT_PATH,
    MAX_EXPORT_MEMBERS,
    ControlExec,
    ManagedInstance,
    argv_contract_attempts_export_members,
)

LEGACY_CID = "aaa111"
CONTRACT_CID = "bbb222"
ATTEMPT = "2026-11-06T08:50:00.000000Z"


@pytest.fixture(autouse=True)
def _forget_action_modes():
    from agent_dashboard.contract_activity import clear_action_modes

    clear_action_modes()
    yield
    clear_action_modes()


def _fig(value, unit, basis="measured", reason=None) -> dict:
    fig = {"value": value, "unit": unit, "basis": basis}
    if reason is not None:
        fig["reason"] = reason
    return fig


def _contract_result(*, now: float, estimated: bool = False) -> dict:
    """A simple-coding-agent Status Snapshot mid-attempt (synthetic)."""
    from agent_operator_contract import documents

    result = json.loads(documents.load_fixture("status-active")["stdout"])["result"]
    result = copy.deepcopy(result)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    result["identity"]["backend"] = "simple-coding-agent"
    result["instance"]["observed_at"] = stamp
    result["intake"]["observed_at"] = stamp
    used_basis = "estimated" if estimated else "measured"
    current = result["current_attempt"]
    current["attempt_id"] = ATTEMPT
    current["observed_at"] = stamp
    current["native_phase"] = "model_running"
    current["budget"] = {
        "raw_tokens": _fig(3931510, "tokens", used_basis),
        "effective_tokens": _fig(3931510, "tokens", "estimated"),
        "enforced_tokens": "raw",
        "limits": [
            {
                "name": "raw_tokens",
                "used": _fig(3931510, "tokens", used_basis),
                "limit": _fig(12000000, "tokens", "configured"),
            },
            {
                "name": "cost_usd",
                "used": _fig(None, "usd", "unavailable", "no live cost figure"),
                "limit": _fig(5, "usd", "configured"),
            },
            {
                "name": "turns",
                "used": _fig(51, "count"),
                "limit": _fig(240, "count", "configured"),
            },
        ],
    }
    current["figures"] = {
        "cache_hit_rate": _fig(0.97, "ratio"),
        "context_used": _fig(100343, "tokens"),
        "context_peak": _fig(100400, "tokens", "estimated"),
        "context_window": _fig(400000, "tokens", "configured"),
        "continuations": _fig(0, "count", "configured"),
        "turns": _fig(51, "count"),
        "elapsed_seconds": _fig(883, "seconds"),
        "native.soft_threshold_tokens": _fig(7200000, "tokens", "configured"),
        "native.auto_compact_threshold": _fig(367000, "tokens", "configured"),
        "native.compactions": _fig(0, "count"),
        "native.continuation_max": _fig(6, "count", "configured"),
        "native.input_tokens": _fig(224781, "tokens"),
        "native.output_tokens": _fig(34623, "tokens"),
        "native.timeout_seconds": _fig(3600, "seconds", "configured"),
    }
    return result


def _make_client(*, now: float | None = None, contract: dict | None = None):
    """One legacy and one contract instance, both mid-attempt."""
    at = time.time() if now is None else now
    gateway = FakeGateway(
        [
            ManagedInstance("legacy-0", LEGACY_CID, "running"),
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
    gateway.set_snapshot(
        LEGACY_CID,
        fresh_snapshot(load_snapshot("snapshot-attempt-in-progress.json"), at),
    )
    gateway.set_contract_snapshot(
        CONTRACT_CID, contract if contract is not None else _contract_result(now=at)
    )
    state = FleetState()
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=at))
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), gateway


def _cockpit_layout(body: str) -> list[tuple[str, str]]:
    """``(column, module title)`` pairs in DOM order, e.g. ``("control", "01 // ...")``."""
    layout: list[tuple[str, str]] = []
    for chunk in body.split('data-col="')[1:]:
        column = chunk.partition('"')[0]
        for title in re.findall(r"<h3[^>]*>(\d\d // [^<]+)</h3>", chunk):
            layout.append((column, title))
    return layout


def _row(body: str, name: str) -> str:
    """One rail item's markup."""
    start = body.index(f'data-instance="{name}"')
    return body[start : body.index("</li>", start)]


def _matrix_row(body: str, name: str) -> str:
    table = body.partition('<table class="fleet">')[2]
    start = table.index(f'<div class="inst-name">{name}</div>')
    return table[start : table.index("</tr>", start)]


# --- parity: the cockpit, the rail and the matrix --------------------------------


def test_cockpit_modules_and_columns_match_the_legacy_cockpit():
    client, _ = _make_client()
    legacy = _cockpit_layout(client.get("/instances/legacy-0").text)
    contract = _cockpit_layout(client.get("/instances/web-0").text)
    assert legacy == [
        ("control", "01 // Control console"),
        ("control", "02 // Identity &amp; last attempt"),
        ("telemetry", "03 // Activity"),
        ("telemetry", "04 // Current attempt"),
        ("history", "05 // Attempt statistics"),
        ("history", "06 // Recent events"),
    ]
    assert contract == legacy


def test_cockpit_modules_are_collapsible_with_stable_keys_on_both_paths():
    """Every module is a <details> bar with the same persist key on both paths.

    01–06 render as `<details class="vc-module" data-persist="cockpit-NN">`
    with a `<summary class="vc-module-bar">` carrying the module title as a
    heading, defaulting to open; the idle 03 Activity placeholder shares the
    live Activity key, so one stored choice covers both variants.
    """
    client, _ = _make_client()
    for path in ("legacy-0", "web-0"):
        body = client.get(f"/instances/{path}").text
        for key, title in (
            ("cockpit-01", "01 // Control console"),
            ("cockpit-02", "02 // Identity &amp; last attempt"),
            ("cockpit-03", "03 // Activity"),
            ("cockpit-04", "04 // Current attempt"),
            ("cockpit-05", "05 // Attempt statistics"),
            ("cockpit-06", "06 // Recent events"),
        ):
            module = body.partition(f'data-persist="{key}"')[2].partition(
                "</details>"
            )[0]
            assert module, (path, key)
            assert "vc-module-bar" in module and "<summary" in module, (path, key)
            assert title in module, (path, key, title)
        assert body.count('data-persist="cockpit-') == 6, path
        assert "<section" not in body, path


def test_cockpit_idle_activity_shares_the_live_activity_key():
    """Without a current attempt both paths keep one shared Activity key."""
    from agent_operator_contract import documents

    idle = json.loads(documents.load_fixture("status-idle")["stdout"])["result"]
    client, _ = _make_client(contract=idle)
    for path in ("legacy-0", "web-0"):
        body = client.get(f"/instances/{path}").text
        assert "No attempt in progress." in body, path
        activity = body.partition('data-persist="cockpit-03"')[2].partition(
            "</details>"
        )[0]
        assert "03 // Activity" in activity, path
        assert "<summary" in activity, path


def test_current_attempt_rows_match_the_legacy_layout():
    client, _ = _make_client()
    rows = re.compile(r"<dt>(.*?)</dt>", re.S)
    legacy_body = client.get("/instances/legacy-0").text
    contract_body = client.get("/instances/web-0").text

    def current_rows(body: str) -> list[str]:
        module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
        cells = []
        for cell in rows.findall(module):
            cell = re.sub(r"<span[^>]*>.*?</span>", "", cell, flags=re.S)
            cells.append(re.sub(r"<[^>]+>", "", cell).strip())
        return cells

    legacy_rows = current_rows(legacy_body)
    contract_rows = current_rows(contract_body)
    # The Current attempt module keeps the same facts on both paths: the
    # trimmed base rows, then the Main context block (Usable Threshold with
    # "N left", the native Handoff Threshold, the Model Context Window as a
    # number, Peak, Handoffs and Sub-agents). The legacy auto-compact
    # threshold is reported, so its row is there too.
    for label in (
        "Budget used",
        "Hard ceiling",
        "Soft threshold",
        "Soft crossed",
        "Turns",
        "Cache hit rate",
        "Main context",
        "Usable Threshold",
        "Handoff Threshold",
        "Auto-compact threshold",
        "Model Context Window",
        "Peak",
        "Handoffs",
        "Sub-agents",
    ):
        assert label in legacy_rows, label
        assert label in contract_rows, label
    shared = [label for label in contract_rows if label in legacy_rows]
    assert shared == [label for label in legacy_rows if label in contract_rows]
    assert 'class="budget-bar' in contract_body.partition("04 // Current attempt")[2]
    # The duplicated rows are gone on both paths: no old Main context row
    # with a window, no separate Auto-compact or Compactions rows, and no
    # continuation tail on Turns.
    for body in (legacy_body, contract_body):
        module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
        assert "of window" not in module
        assert "continuation " not in module
        assert len(re.findall(r"<dt>Auto-compact threshold", module)) == 1
        assert len(re.findall(r"<dt>Compactions", module)) <= 1


def test_rail_shows_the_budget_bar_for_both_paths():
    client, _ = _make_client()
    body = client.get("/").text
    for name in ("legacy-0", "web-0"):
        item = _row(body, name)
        assert "vc-mini-bar" in item, name
        assert "budget-fill" in item, name
        assert "budget-tick" in item, name
    contract = _row(body, "web-0")
    # 3,931,510 of 12,000,000 with the soft threshold at 7,200,000.
    assert "width: 32.8%" in contract
    assert "left: 60.0%" in contract


def test_matrix_figure_cells_render_for_both_paths():
    client, _ = _make_client()
    body = client.get("/").text
    contract = _matrix_row(body, "web-0")
    assert "3,931,510 / 12,000,000" in contract
    assert 'class="budget-bar' in contract
    # Main context compares used against the auto-compact threshold here.
    assert "100,343 / 367,000" in contract
    assert "ctx-bar" in contract
    assert "↻" not in contract  # no continuations yet
    assert ">51 <span" in contract  # turns
    assert "97%" in contract  # cache hit rate
    assert "/instances/web-0/history" in contract  # Logs, like a legacy row
    legacy = _matrix_row(body, "legacy-0")
    assert legacy.count('<div class="figure">') == contract.count('<div class="figure">')
    # The legacy Main context cell compares against its auto-compact threshold.
    assert "148,000 (+2) / 190,000" in legacy
    assert "ctx-bar" in legacy


def _fixture_result(name: str) -> dict:
    """The ``result`` of a pinned package ``status`` fixture."""
    from agent_operator_contract import documents

    return json.loads(documents.load_fixture(name)["stdout"])["result"]


def _spend_table(body: str) -> str:
    """The Spend by origin table markup in a cockpit body."""
    module = body.partition("04 // Current attempt")[2]
    table = module.partition('<table class="spend">')[2]
    return table.partition("</table>")[0]


def test_1_1_matrix_cell_and_cockpit_render_token_figures():
    """A coding-agent 1.1 instance: anchored context and an estimated origin."""
    client, _ = _make_client(contract=_fixture_result("status-active-1-1"))
    matrix = _matrix_row(client.get("/").text, "web-0")
    # Main context compares used against the Usable Threshold, solid while the
    # figure is anchored, with the continuations chip and the reason.
    assert "98,234 / 140,000" in matrix
    assert '<div class="budget-bar ctx-bar"' in matrix
    assert "↻1" in matrix
    assert "anchored on provider-reported input" in matrix
    body = client.get("/instances/web-0").text
    module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
    # Main context block: scale to the Handoff Threshold, danger tick at the
    # compared threshold, grey tick at the peak, facts with N left.
    assert "0 … 150,000 (Handoff Threshold)" in module
    assert "140,000" in module and "41,766 left" in module
    assert "150,000" in module
    assert "200,000" in module
    assert "0 … 200,000 (Model Context Window)" not in module
    assert "Handoffs" in module
    assert "Sub-agents" in module and "running" in module
    # Spend by origin: known origins, Total from budget totals, Limit row
    # with the enforced tag and both percentages.
    spend = _spend_table(body)
    for origin in ("main", "subagent", "handoff"):
        assert f"<th>{origin}" in spend
    assert "≤ upper bound" in spend and "spend-est" in spend
    assert "upper bound: worst-case charge" in body
    assert "<th>Total</th>" in spend and "82,000" in spend and "256,221" in spend
    assert "$3.49" in spend
    assert "Limit" in spend and "enforced-tag" in spend
    assert "12.8%" in spend and "17.5%" in spend


def test_1_1_local_estimate_context_is_hatched():
    """A local-estimate context figure hatches the Main context bars."""
    result = _fixture_result("status-active-1-1")
    result = copy.deepcopy(result)
    result["current_attempt"]["figures"]["context_used"] = _fig(
        98234, "tokens", "estimated", "local estimate, no measured response yet"
    )
    client, _ = _make_client(contract=result)
    matrix = _matrix_row(client.get("/").text, "web-0")
    assert "98,234 / 140,000" in matrix
    assert "ctx-bar hatched" in matrix
    body = client.get("/instances/web-0").text
    module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
    assert "ctx-bar hatched" in module
    assert "local estimate, no measured response yet" in body


def test_1_1_unavailable_spend_cells_stay_unknown():
    """Unavailable by_origin cells never render as zero."""
    client, _ = _make_client(contract=_fixture_result("status-active-1-1"))
    body = client.get("/instances/web-0").text
    spend = _spend_table(body)
    assert "Per-origin spend:" in body and "not recorded" in body
    assert ">0<" not in spend and ">0.00<" not in spend
    # Totals stay valid while the handoff cells read unknown.
    assert "82,000" in spend and "1,590,000" in spend and "256,221" in spend


def test_simple_coding_agent_renders_auto_compact_and_fallback():
    """No context_threshold, no by_origin: auto-compact compare + fallback."""
    client, _ = _make_client()
    matrix = _matrix_row(client.get("/").text, "web-0")
    assert "100,343 / 367,000" in matrix
    assert "ctx-bar" in matrix
    body = client.get("/instances/web-0").text
    module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
    assert "0 … 400,000 (Model Context Window)" in module
    assert "Auto-compact threshold" in module and "367,000" in module
    assert "Usable Threshold" in module
    assert "reports no per-origin spend" in module
    assert "Tokens by category" in module and "224,781" in module
    # The old duplicated rows are gone: no Effective tokens, no continuation
    # tail, no separate Compactions row (it lists under Other figures).
    assert "Effective tokens" not in module
    assert "continuation " not in module
    assert "<dt>Compactions</dt>" not in module
    assert "native.compactions" in module


def test_legacy_path_renders_the_same_main_context_block():
    """The legacy path renders the same elements, unknown where it lacks them."""
    client, _ = _make_client()
    body = client.get("/instances/legacy-0").text
    module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
    for label in (
        "Main context",
        "Usable Threshold",
        "Handoff Threshold",
        "Model Context Window",
        "Peak",
        "Handoffs",
        "Sub-agents",
    ):
        assert label in module
    assert "Handoff Threshold <span class=\"native-tag\">native</span>" in module
    assert "Auto-compact threshold <span class=\"native-tag\">native</span>" in module
    assert "reports no per-origin spend" in module
    assert "Tokens by category" in module


def test_idle_contract_row_has_no_bar_and_no_figures():
    from agent_operator_contract import documents

    idle = json.loads(documents.load_fixture("status-idle")["stdout"])["result"]
    client, _ = _make_client(contract=idle)
    body = client.get("/").text
    assert "vc-mini-bar" not in _row(body, "web-0")
    assert 'class="budget-bar' not in _matrix_row(body, "web-0")


# --- Last cells: a stale Halt is history, like the legacy path -----------------


def test_restarted_contract_row_hides_a_stale_halt_in_its_last_cells():
    """A restarted contract instance shows its Last cells without a stale Halt.

    The offline snapshot still records the previous process's Halt, but the
    rail's Last item and the matrix Last column render only the last
    finished attempt — the same ``#<n> · <outcome>`` shape the legacy path
    shows in the same slot.
    """
    from agent_dashboard.collector import GOOD, InstancePoll, PollOutcome

    at = time.time()
    legacy = fresh_snapshot(load_snapshot("snapshot-attempt-in-progress.json"), at)
    contract = _contract_result(now=at)
    contract["instance"]["last_halt"] = {
        "reason": "startup-check-refused",
        "detail": "pinned effort mismatch",
        # Older than identity.process_started_at (2026-11-06T08:00:00Z).
        "at": "2026-11-05T16:35:05Z",
    }
    state = FleetState()
    asyncio.run(
        state.apply_cycle(
            [
                ManagedInstance("legacy-9", LEGACY_CID, "exited"),
                ManagedInstance(
                    "web-9",
                    CONTRACT_CID,
                    "exited",
                    path=CONTRACT_PATH,
                    instance="web-9",
                    exec_user="agent",
                    backend="simple-coding-agent",
                ),
            ],
            {
                LEGACY_CID: InstancePoll(PollOutcome(GOOD, "", at), legacy),
                CONTRACT_CID: InstancePoll(
                    PollOutcome(GOOD, "", at),
                    contract,
                    offline_key="2026-11-06T09:58:12Z",
                ),
            },
            now=at,
        )
    )
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=FakeGateway(),
        start_poller=False,
    )
    body = TestClient(app, base_url="http://localhost").get("/").text
    legacy_rail = _row(body, "legacy-9")
    assert "#961 · complete" in legacy_rail
    assert "Halted" not in legacy_rail
    contract_rail = _row(body, "web-9")
    assert "#41 · Delivered" in contract_rail
    assert "Halted" not in contract_rail
    legacy_cell = _matrix_row(body, "legacy-9")
    assert "#961 · complete" in legacy_cell
    assert "Halted" not in legacy_cell
    contract_cell = _matrix_row(body, "web-9")
    assert "#41 · Delivered" in contract_cell
    assert "Halted" not in contract_cell


# --- the gauge view model ---------------------------------------------------------


def test_gauge_reads_the_enforced_budget_soft_tick_and_native_rows():
    detail = read_contract_snapshot(_contract_result(now=time.time()))
    assert detail is not None and detail.current is not None
    g = detail.current.gauge
    assert g.enforced == "raw"
    assert g.budget_has_bar and g.budget_has_tick
    assert g.budget_used_pct == 32.8
    assert g.budget_soft_pct == 60.0
    assert not g.budget_hatched
    assert g.soft_crossed is False
    assert g.budget_used.text == "3,931,510"  # no unit word in this layout
    assert g.hard_ceiling.text == "12,000,000"
    assert g.soft_threshold.text == "7,200,000"
    assert (g.turns.text, g.turns_max.text) == ("51", "240")
    assert (g.continuation_index.text, g.continuation_max.text) == ("0", "6")
    assert g.cache_hit.text == "97%"
    assert (g.ctx_main.text, g.ctx_window.text, g.ctx_peak.text) == (
        "100,343",
        "400,000",
        "100,400",
    )
    assert g.ctx_auto_compact.text == "367,000"
    assert g.compactions.text == "0"
    assert [lim.name for lim in g.other_limits] == ["cost_usd"]
    assert [row.label for row in g.tokens] == ["input_tokens", "output_tokens"]
    # Figures with a named row are not repeated under "Other figures";
    # Compactions has no named row and lists under Other figures.
    assert [row.name for row in g.other_figures] == [
        "elapsed_seconds",
        "native.compactions",
        "native.timeout_seconds",
    ]
    assert (g.budget_text, g.budget_basis) == ("3,931,510 / 12,000,000", "measured")


def test_gauge_estimated_budget_is_hatched():
    detail = read_contract_snapshot(_contract_result(now=time.time(), estimated=True))
    assert detail is not None and detail.current is not None
    assert detail.current.gauge.budget_hatched


def test_gauge_effective_backend_without_native_names():
    """coding-agent: effective tokens enforced, no soft threshold, no turns."""
    from agent_operator_contract import documents

    result = json.loads(documents.load_fixture("status-active")["stdout"])["result"]
    detail = read_contract_snapshot(result)
    assert detail is not None and detail.current is not None
    g = detail.current.gauge
    assert g.enforced == "effective"
    assert g.budget_has_bar and not g.budget_has_tick
    assert g.budget_used.text == "412,530"
    assert g.soft_crossed is None
    assert g.soft_threshold.state == "unknown"
    assert g.turns.state == "na"
    assert {lim.name for lim in g.other_limits} == {"cost_usd", "wall_clock_seconds"}


def test_gauge_without_an_enforced_budget_has_no_bar():
    from agent_operator_contract import documents

    result = json.loads(documents.load_fixture("status-active")["stdout"])["result"]
    result["current_attempt"]["budget"]["enforced_tokens"] = "none"
    detail = read_contract_snapshot(result)
    assert detail is not None and detail.current is not None
    assert not detail.current.gauge.budget_has_bar
    assert detail.current.gauge.budget_text == "unavailable"


# --- Activity: Now / Last call from the Attempt Archive ---------------------------


def _events(*rows: tuple[str, str, str]) -> bytes:
    return b"".join(
        json.dumps(
            {"at": at, "attempt_id": ATTEMPT, "event": event, "level": "info", "text": text}
        ).encode()
        + b"\n"
        for at, event, text in rows
    )


ARCHIVE = {
    "events.jsonl": _events(
        ("2026-11-06T09:00:00Z", "claim_opened", "claimed issue #42"),
        ("2026-11-06T09:00:01Z", "native.model_response", "-> 0001_model_response.txt (chars=9)"),
        ("2026-11-06T09:00:02Z", "native.tool_call", "Bash [main] -> 0002_tool_call.json"),
        ("2026-11-06T09:01:20Z", "native.tool_result", "Bash [main] -> 0003_tool_result.json"),
        ("2026-11-06T09:01:21Z", "native.model_response", "-> 0004_model_response.txt (chars=21)"),
        ("2026-11-06T09:01:22Z", "native.tool_call", "Bash [main] -> 0005_tool_call.json"),
    ),
    "0001_model_response.txt": b"Starting.",
    "0002_tool_call.json": json.dumps(
        {"command": "uv run ruff check", "description": "Lint the tree"}
    ).encode(),
    "0003_tool_result.json": json.dumps(
        {"stdout": "All checks passed!", "stderr": "", "interrupted": False}
    ).encode(),
    "0004_model_response.txt": b"Running the suite now.",
    "0005_tool_call.json": json.dumps(
        {"command": "uv run pytest -q", "description": "Run full test suite"}
    ).encode(),
}


def test_activity_renders_the_legacy_now_and_last_call_panes():
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    body = client.get("/instances/web-0/activity").text
    # The legacy widget's markup, fed from the archive.
    assert 'class="activity-now activity-now-tool"' in body
    assert "<strong>Bash</strong>" in body
    assert "Run full test suite" in body
    assert "uv run pytest -q" in body
    assert "Last call" in body
    assert "Lint the tree" in body
    assert "All checks passed!" in body
    assert "took 78 s" in body
    # The summary line, as for a legacy instance.
    assert "<strong>Bash</strong> running" in body
    # Links open the contract Attempt page (no Attempt-log query).
    attempt_url = f"/instances/web-0/attempt/{quote(ATTEMPT, safe='')}"
    assert f'href="{attempt_url}"' in body
    assert "?q=" not in body
    # Two execs: the events, then every Evidence file in one export.
    assert [call[3] for call in gateway.contract_members_calls] == [
        ("events.jsonl",),
        (
            "0005_tool_call.json",
            "0002_tool_call.json",
            "0003_tool_result.json",
            "0004_model_response.txt",
        ),
    ]


def test_activity_model_working_after_the_last_result():
    archive = dict(ARCHIVE)
    archive["events.jsonl"] = ARCHIVE["events.jsonl"].rsplit(b"\n", 2)[0] + b"\n"
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, archive)
    body = client.get("/instances/web-0/activity").text
    assert 'class="activity-now activity-now-model"' in body
    assert "Model is working" in body
    assert "Running the suite now." in body
    assert "Lint the tree" in body


def test_activity_shows_the_agent_step_after_the_model_finished():
    archive = dict(ARCHIVE)
    archive["events.jsonl"] = ARCHIVE["events.jsonl"].rsplit(b"\n", 2)[0] + b"\n" + _events(
        ("2026-11-06T09:01:30Z", "native.model_execution_finished", "status=succeeded"),
        ("2026-11-06T09:01:31Z", "native.final_check_started", "check=uv run pytest"),
    )
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, archive)
    body = client.get("/instances/web-0/activity").text
    assert 'class="activity-now activity-now-step"' in body
    assert "<strong>Final check started</strong>" in body
    assert "check=uv run pytest" in body
    assert "Model is working" not in body
    assert "Lint the tree" in body


def test_activity_falls_back_to_the_snapshot_when_the_archive_is_unreadable():
    client, gateway = _make_client()  # no archive scripted: not_found
    body = client.get("/instances/web-0/activity").text
    assert "Tool calls unavailable" in body
    assert "model_running" in body
    assert "Last call" not in body
    # No retry on a failed read: one export, then the fallback.
    assert len(gateway.contract_members_calls) == 1


def test_archive_events_map_native_evidence_events_onto_legacy_rows():
    rows = read_archive_events(ARCHIVE["events.jsonl"] + b"not json\n")
    assert [row.event for row in rows] == [
        "claim_opened",
        "model_response",
        "tool_call",
        "tool_result",
        "model_response",
        "tool_call",
        "unparsable_line",
    ]
    assert rows[2].evidence is not None
    assert (rows[2].evidence.tool, rows[2].evidence.thread, rows[2].evidence.file) == (
        "Bash",
        "main",
        "0002_tool_call.json",
    )
    assert rows[0].level == "INFO"
    assert rows[2].timestamp_text == "2026-11-06T09:00:02Z"


# --- Activity from the Transcript (a backend whose events name no Evidence) -------


def _transcript(*records: dict) -> bytes:
    return b"".join(
        json.dumps({**record, "seq": seq}).encode() + b"\n"
        for seq, record in enumerate(records, 1)
    )


def _response(
    at: str, text: str, *calls: tuple[str, str, dict], thinking: str = ""
) -> dict:
    content: list[dict] = []
    if thinking:
        content.append({"type": "thinking", "thinking": thinking})
    if text:
        content.append({"type": "text", "text": text})
    return {
        "kind": "response",
        "conversation": "step/process/1",
        "at": at,
        "message": {
            "type": "ai",
            "content": content,
            "tool_calls": [
                {"name": name, "id": call_id, "args": args}
                for name, call_id, args in calls
            ],
        },
    }


def _request(at: str, *results: tuple[str, str]) -> dict:
    return {
        "kind": "request",
        "conversation": "step/process/1",
        "at": at,
        "new_messages": [
            {"type": "tool", "content": content, "tool_call_id": call_id}
            for call_id, content in results
        ],
    }


STEP_EVENTS = _events(
    ("2026-11-06T09:00:00Z", "claim_opened", "claim opened implement#42/1"),
    ("2026-11-06T09:00:01Z", "native.step_opened", "step opened process#1"),
)

TRANSCRIPT = _transcript(
    _request("2026-11-06T09:00:02Z"),
    _response(
        "2026-11-06T09:00:04Z",
        "Editing the module.",
        ("edit_file", "t1", {"path": "src/pricing.py", "old_string": "a", "new_string": "b"}),
        thinking="Private musing.",
    ),
    _request("2026-11-06T09:00:05Z", ("t1", "edited 'src/pricing.py'")),
    _response(
        "2026-11-06T09:00:07Z",
        "",
        ("run_command", "t2", {"command": "uv run pytest -q"}),
    ),
)


def test_activity_reads_the_transcript_when_the_events_name_no_evidence():
    client, gateway = _make_client()
    gateway.set_contract_archive(
        CONTRACT_CID,
        ATTEMPT,
        {"events.jsonl": STEP_EVENTS, "transcript.jsonl": TRANSCRIPT},
    )
    body = client.get("/instances/web-0/activity").text
    assert 'class="activity-now activity-now-tool"' in body
    assert "<strong>run_command</strong> running" in body
    assert "uv run pytest -q" in body
    assert "Last call" in body
    assert "<strong>edit_file</strong>" in body
    assert "src/pricing.py" in body
    assert "- a\n+ b" in body
    assert "edited &#39;src/pricing.py&#39;" in body
    assert "took 1.0 s" in body
    # Two execs: the events, then the transcript (it carries the Evidence).
    assert [call[3] for call in gateway.contract_members_calls] == [
        ("events.jsonl",),
        ("transcript.jsonl",),
    ]


def test_activity_model_working_after_a_transcript_tool_result():
    transcript = TRANSCRIPT.rsplit(b"\n", 2)[0] + b"\n"
    client, gateway = _make_client()
    gateway.set_contract_archive(
        CONTRACT_CID,
        ATTEMPT,
        {"events.jsonl": STEP_EVENTS, "transcript.jsonl": transcript},
    )
    body = client.get("/instances/web-0/activity").text
    assert 'class="activity-now activity-now-model"' in body
    assert "model working" in body
    assert "last: edit_file" in body
    # The model's text wins over its thinking.
    assert "Editing the module." in body
    assert "Private musing." not in body


def test_activity_without_a_transcript_shows_the_latest_step():
    # Nothing says the model is running: the latest event is the step.
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, {"events.jsonl": STEP_EVENTS})
    body = client.get("/instances/web-0/activity").text
    assert 'class="activity-now activity-now-step"' in body
    assert "<strong>Step opened</strong>" in body
    assert "step opened process#1" in body
    assert "Model is working" not in body
    assert "Last call" not in body
    assert "Could not read" not in body


def test_activity_skips_the_transcript_when_the_events_name_evidence():
    client, gateway = _make_client()
    gateway.set_contract_archive(
        CONTRACT_CID, ATTEMPT, {**ARCHIVE, "transcript.jsonl": TRANSCRIPT}
    )
    client.get("/instances/web-0/activity")
    assert ("transcript.jsonl",) not in [
        call[3] for call in gateway.contract_members_calls
    ]


def test_transcript_maps_onto_legacy_rows_and_evidence_files():
    subagent = _response(
        "2026-11-06T09:00:08Z", "", ("read_file", "s1", {"path": "x"}), thinking="Look."
    )
    subagent["conversation"] = "subagent:call-9"
    read = read_transcript(
        TRANSCRIPT
        + json.dumps(subagent).encode()
        + b"\nnot json\n"
        + b'{"kind": "HumanMessage", "content": "step-end shape"}\n'
    )
    assert [(row.event, row.detail) for row in read.events] == [
        ("model_request", ""),
        ("model_response", "-> 0001_model_response.txt (chars=19)"),
        ("tool_call", "edit_file [main] -> 0002_tool_call.json"),
        ("tool_result", "edit_file [main] -> 0003_tool_result.json"),
        ("model_request", ""),
        ("model_response", ""),
        ("tool_call", "run_command [main] -> 0004_tool_call.json"),
        ("model_response", "-> 0005_model_response.txt (chars=5)"),
        ("tool_call", "read_file [subagent:call-9] -> 0006_tool_call.json"),
    ]
    assert read.events[2].evidence is not None
    assert read.events[2].timestamp_text == "2026-11-06T09:00:04Z"
    assert read.files is not None
    assert read.files["0001_model_response.txt"] == b"Editing the module."
    assert json.loads(read.files["0004_tool_call.json"]) == {"command": "uv run pytest -q"}
    assert read.files["0003_tool_result.json"] == b"edited 'src/pricing.py'"
    # Thinking stands in for a response without text.
    assert read.files["0005_model_response.txt"] == b"Look."


# --- multi-member export: argv and verification -----------------------------------


def test_export_members_argv_is_pinned():
    assert argv_contract_attempts_export_members("plain-1", ["a.json", "b.json"]) == [
        "attempts",
        "export",
        "plain-1",
        "--path",
        "a.json",
        "--path",
        "b.json",
    ]


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["a"] * 2,
        [f"{n}.json" for n in range(MAX_EXPORT_MEMBERS + 1)],
        "events.jsonl",
        ["../escape"],
        ["/abs"],
    ],
)
def test_export_members_argv_rejects_bad_path_lists(paths):
    with pytest.raises(ValueError):
        argv_contract_attempts_export_members("plain-1", paths)


def _tar(files: dict[str, bytes], *, listed: dict[str, bytes] | None = None) -> bytes:
    """An export tar whose manifest lists ``listed`` (default: the members)."""
    listed = files if listed is None else listed
    manifest = {
        "contract": "1.0",
        "attempt": {
            "attempt_id": ATTEMPT,
            "issue": {"number": 42, "title": "x"},
            "started_at": "2026-11-06T08:50:00Z",
            "finished_at": None,
            "lifecycle_state": "running",
            "attention_required": False,
            "sealed": False,
            "sealed_at": None,
            "outcome": None,
            "delivery": None,
        },
        "files": [
            {
                "kind": "other",
                "path": path,
                "size": len(data),
                "media_type": "application/octet-stream",
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for path, data in listed.items()
        ],
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        raw = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
        for path, data in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_export_members_verify_against_the_manifest():
    good = _tar({"events.jsonl": b"one\n"})
    result = parse_export_members(good, 0, ["events.jsonl"])
    assert result.ok and result.members == {"events.jsonl": b"one\n"}
    torn = _tar({"events.jsonl": b"one\ntwo\n"}, listed={"events.jsonl": b"one\n"})
    result = parse_export_members(torn, 0, ["events.jsonl"])
    assert not result.ok
    assert "manifest size" in (result.error or "")


def test_fetch_members_never_retries_a_torn_read():
    """A torn read is discarded, not retried: the widget keeps last good."""
    torn = _tar({"events.jsonl": b"one\ntwo\n"}, listed={"events.jsonl": b"one\n"})
    calls = []

    async def fetch():
        calls.append(1)
        return ControlExec(torn, b"", 0)

    result = asyncio.run(fetch_members(fetch, ["events.jsonl"]))
    assert not result.ok
    assert "manifest size" in (result.error or "")
    assert len(calls) == 1


# --- Activity from 1.2 manifest action fields (both backends) ----------------
#
# The archive is backend-neutral since contract 1.2: the same pinned
# ``attempts-show-tool-calls`` manifest drives Now / Last call on a
# simple-coding-agent snapshot and on a coding-agent snapshot.


def _pinned_show_exec() -> ControlExec:
    """The pinned 1.2 ``attempts-show-tool-calls`` fixture as a show exec."""
    from agent_operator_contract import documents

    fixture = documents.load_fixture("attempts-show-tool-calls")
    assert fixture["exit_code"] == 0
    return ControlExec(
        stdout=fixture["stdout"].encode(), stderr=b"", returncode=0
    )


def _pinned_members() -> dict[str, bytes]:
    """Small member bytes for every artifact path the pinned show names."""
    return {
        "artifacts/0001_tool_call.json": json.dumps(
            {"command": "rg --files", "description": "List files"}
        ).encode(),
        "artifacts/0002_tool_result.json": json.dumps(
            {"stdout": "src/a.py\nsrc/b.py\n", "stderr": "", "interrupted": False}
        ).encode(),
        "artifacts/0003_model_output.json": json.dumps(
            {"text": "Two modules found."}
        ).encode(),
        "artifacts/0004_tool_call.json": json.dumps(
            {"pattern": "TODO", "description": "Find todos"}
        ).encode(),
        "artifacts/0005_tool_result.json": json.dumps(
            {"stdout": "src/a.py:1: TODO x\n", "stderr": "", "interrupted": False}
        ).encode(),
        "artifacts/0006_model_output.json": json.dumps({"text": "One todo."}).encode(),
        "artifacts/0007_tool_call.json": json.dumps(
            {"command": "uv run pytest -q", "description": "Run full test suite"}
        ).encode(),
    }


def _client_with_pinned_archive(*, backend: str):
    """A running contract instance whose archive is the pinned 1.2 fixture."""
    from agent_operator_contract import documents

    at = time.time()
    name = "simple" if backend == "simple-coding-agent" else "coding"
    if backend == "simple-coding-agent":
        contract = _contract_result(now=at)
    else:
        contract = json.loads(documents.load_fixture("status-active")["stdout"])[
            "result"
        ]
    attempt_id = contract["current_attempt"]["attempt_id"]
    gateway = FakeGateway(
        [
            ManagedInstance(
                name,
                CONTRACT_CID,
                "running",
                path=CONTRACT_PATH,
                instance=name,
                exec_user="agent",
                backend=backend,
            )
        ]
    )
    gateway.set_contract_snapshot(CONTRACT_CID, contract)
    state = FleetState()
    asyncio.run(run_cycle(state, gateway, max_concurrent_execs=4, now=at))
    gateway.set_contract_attempt_show(CONTRACT_CID, attempt_id, _pinned_show_exec())
    gateway.set_contract_archive(CONTRACT_CID, attempt_id, _pinned_members())
    app = create_app(
        state=state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), gateway, name, attempt_id


def _activity_uses_manifest_actions(body: str, gateway: FakeGateway) -> None:
    # The latest dated action is the lone Bash call: awaiting its result.
    assert 'class="activity-now activity-now-tool"' in body
    assert "<strong>Bash</strong> running" in body
    assert "uv run pytest -q" in body
    # Last call is the latest dated complete pair (Grep), exactly paired.
    assert "Last call" in body
    assert "Grep" in body
    assert "TODO" in body
    assert "paired by order" not in body
    # Two execs: a fresh complete show, then one multi-member export.
    assert len(gateway.contract_show_calls) == 1
    assert [call[3] for call in gateway.contract_members_calls] == [
        (
            "artifacts/0007_tool_call.json",
            "artifacts/0004_tool_call.json",
            "artifacts/0005_tool_result.json",
            "artifacts/0006_model_output.json",
        ),
    ]


def test_activity_reads_manifest_actions_on_simple_coding_agent():
    client, gateway, name, _ = _client_with_pinned_archive(
        backend="simple-coding-agent"
    )
    body = client.get(f"/instances/{name}/activity").text
    _activity_uses_manifest_actions(body, gateway)


def test_activity_reads_manifest_actions_on_coding_agent():
    client, gateway, name, _ = _client_with_pinned_archive(backend="coding-agent")
    body = client.get(f"/instances/{name}/activity").text
    _activity_uses_manifest_actions(body, gateway)


def test_activity_remembers_fallback_archives_without_action_fields():
    """A 1.0 show keeps the events path (and its heuristic labels)."""
    client, gateway = _make_client()
    gateway.set_contract_archive(CONTRACT_CID, ATTEMPT, ARCHIVE)
    body = client.get("/instances/web-0/activity").text
    assert "<strong>Bash</strong>" in body
    # The show named no action fields, so the events path ran instead.
    assert gateway.contract_show_calls != []
    assert ("events.jsonl",) in [call[3] for call in gateway.contract_members_calls]


def _show_without_actions(contract: str) -> ControlExec:
    """The pinned show reduced to its events entry, under ``contract``."""
    payload = json.loads(_pinned_show_exec().stdout)
    payload["contract"] = contract
    payload["result"]["manifest"] = [
        entry
        for entry in payload["result"]["manifest"]
        if entry["kind"] not in ("tool_call", "tool_result", "model_output")
    ]
    return ControlExec(stdout=json.dumps(payload).encode(), stderr=b"", returncode=0)


def test_activity_remembers_a_1_0_show_and_skips_the_next_show():
    client, gateway, name, attempt_id = _client_with_pinned_archive(
        backend="simple-coding-agent"
    )
    gateway.set_contract_attempt_show(
        CONTRACT_CID, attempt_id, _show_without_actions("1.0")
    )
    client.get(f"/instances/{name}/activity")
    client.get(f"/instances/{name}/activity")
    assert len(gateway.contract_show_calls) == 1


def test_activity_rechecks_a_1_2_show_without_action_entries_yet():
    """An early 1.2 refresh with no actions never pins the heuristic path."""
    client, gateway, name, attempt_id = _client_with_pinned_archive(
        backend="simple-coding-agent"
    )
    gateway.set_contract_attempt_show(
        CONTRACT_CID, attempt_id, _show_without_actions("1.2")
    )
    client.get(f"/instances/{name}/activity")
    # The actions appear: the next refresh reads them from a fresh show.
    # The retained view is cleared first: an unchanged change signal would
    # otherwise serve the cached events-path view without re-reading.
    gateway.set_contract_attempt_show(CONTRACT_CID, attempt_id, _pinned_show_exec())
    client.app.state.contract_activity_cache.clear()
    body = client.get(f"/instances/{name}/activity").text
    assert len(gateway.contract_show_calls) == 2
    assert "<strong>Bash</strong> running" in body
    assert "paired by order" not in body


def test_activity_never_runs_a_duplicated_call_id_from_the_manifest():
    client, gateway, name, attempt_id = _client_with_pinned_archive(
        backend="coding-agent"
    )
    payload = json.loads(_pinned_show_exec().stdout)
    manifest = payload["result"]["manifest"]
    duplicate = dict(next(e for e in manifest if e.get("call_id") == "toolu_03"))
    duplicate.update(
        at="2026-11-21T09:04:00Z",
        path="artifacts/0008_tool_call.json",
        sha256="d2" + "0" * 62,
    )
    manifest.append(duplicate)
    gateway.set_contract_attempt_show(
        CONTRACT_CID,
        attempt_id,
        ControlExec(stdout=json.dumps(payload).encode(), stderr=b"", returncode=0),
    )
    body = client.get(f"/instances/{name}/activity").text
    assert "activity-now-tool" not in body
    assert "running" not in body


# --- find_manifest_activity units -------------------------------------------


def _manifest_action(
    position: int,
    *,
    call_id: str | None = None,
    timestamp: str = "",
    output: bool = False,
    duplicate: bool = False,
) -> TimelineAction:
    """One synthetic 1.2-style action for the widget units below."""

    def member(path: str, kind: str, role: str) -> ActionMember:
        return ActionMember(
            path=path,
            kind=kind,
            role=role,
            tool="Bash",
            timestamp_text=timestamp,
            source="manifest",
        )

    if output:
        return TimelineAction(
            key=f"a{position}",
            output=member(f"o{position}.json", "model_output", "output"),
            timestamp_text=timestamp,
            order=position,
        )
    if call_id is None:
        return TimelineAction(
            key=f"a{position}",
            result=member(f"r{position}.json", "tool_result", "result"),
            timestamp_text=timestamp,
            order=position,
        )
    action = TimelineAction(
        key=f"a{position}",
        call=member(f"c{position}.json", "tool_call", "call"),
        timestamp_text=timestamp,
        order=position,
    )
    if not duplicate:
        action = TimelineAction(
            key=action.key,
            call=action.call,
            result=member(f"r{position}.json", "tool_result", "result"),
            paired_exact=True,
            timestamp_text=timestamp,
            order=position,
        )
    return action


def test_manifest_activity_unmatched_call_awaits_its_result():
    from agent_dashboard.contract_activity import find_manifest_activity

    activity = find_manifest_activity(
        (
            _manifest_action(
                0, call_id="c1", timestamp="2026-11-21T09:00:01Z", duplicate=True
            ),
            _manifest_action(
                1, call_id="c2", timestamp="2026-11-21T09:00:05Z", duplicate=True
            ),
        )
    )
    assert activity.state == "tool"
    assert activity.current and activity.current[0].event == "tool_call"


def test_manifest_activity_never_runs_on_results_or_ambiguous_ids():
    from agent_dashboard.contract_actions import TimelineAction
    from agent_dashboard.contract_activity import find_manifest_activity

    only_result = find_manifest_activity((_manifest_action(0, timestamp=""),))
    assert only_result.state == "model"
    assert only_result.current == ()
    paired = _manifest_action(0, call_id="c1", timestamp="2026-11-21T09:00:01Z")
    ambiguous = TimelineAction(
        key="a1",
        call=paired.call,
        result=paired.result,
        paired_exact=False,
        heuristic=False,
        timestamp_text="2026-11-21T09:00:09Z",
        order=1,
    )
    activity = find_manifest_activity((paired, ambiguous))
    assert activity.state == "model"
    assert activity.current == ()


def test_manifest_activity_never_runs_on_a_duplicated_call_id():
    """A duplicated call_id built by build_id_actions never reads as running."""
    from agent_dashboard.contract_actions import build_id_actions
    from agent_dashboard.contract_activity import find_manifest_activity
    from agent_dashboard.contract_attempt import ContractManifestEntry

    def entry(kind: str, path: str, index: int, at: str) -> ContractManifestEntry:
        return ContractManifestEntry(
            kind=kind,
            path=path,
            size=10,
            media_type="application/json",
            sha256="ab" * 32,
            size_text="10 B",
            at=at,
            call_id="c1",
            tool="Bash",
            index=index,
        )

    actions, _ = build_id_actions(
        (
            entry("tool_call", "a.json", 0, "2026-11-21T09:00:01Z"),
            entry("tool_call", "b.json", 1, "2026-11-21T09:00:05Z"),
        )
    )
    assert len(actions) == 2
    assert all(action.call is not None and action.result is None for action in actions)
    activity = find_manifest_activity(actions)
    assert activity.state == "model"
    assert activity.current == ()


def test_manifest_activity_marks_time_unknown_without_a_dated_pair():
    from agent_dashboard.contract_activity import find_manifest_activity

    activity = find_manifest_activity(
        (_manifest_action(0, call_id="c1", timestamp=""),)
    )
    assert activity.state == "model"
    assert activity.time_unknown is True
    assert activity.last_call is not None


def test_manifest_activity_empty_without_actions():
    from agent_dashboard.contract_activity import find_manifest_activity

    assert find_manifest_activity(()).state == "empty"


# --- Cache hit rate: the backend's figure wins over the main cell ---------


_KEEP = object()


def _inclusive_main_contract(*, cache_figure=_KEEP):
    """A coding-agent-shaped snapshot: cache-inclusive main cell (issue #123).

    ``input_tokens`` already counts the cache buckets (6,866,911 in,
    6,438,866 back out), so a locally derived
    ``read / (input + read + write)`` ratio would read ~48%.
    """
    result = _contract_result(now=time.time())
    result["current_attempt"]["budget"]["by_origin"] = {
        "main": {
            "input_tokens": _fig(6866911, "tokens"),
            "cache_read_tokens": _fig(6438866, "tokens"),
            "cache_write_tokens": _fig(0, "tokens"),
            "output_tokens": _fig(1, "tokens"),
            "effective_tokens": _fig(2, "tokens"),
            "cost_usd": _fig(1.0, "usd"),
        }
    }
    figures = result["current_attempt"]["figures"]
    if cache_figure is None:
        figures.pop("cache_hit_rate", None)
    elif cache_figure is not _KEEP:
        figures["cache_hit_rate"] = cache_figure
    return result


def _cache_dd(body: str) -> str:
    """The cockpit 04 module's Cache hit rate value markup."""
    module = body.partition("04 // Current attempt")[2].partition("</details>")[0]
    row = module.partition("<dt>Cache hit rate</dt>")[2]
    return row.partition("</div>")[0]


def _cache_cell(row: str) -> str:
    """The fleet-matrix Cache hit rate cell (the last figure cell)."""
    cells = re.findall(r'<div class="figure">.*?</div>', row, re.S)
    assert len(cells) == 4, cells
    return cells[-1]


def test_cache_hit_rate_shows_the_reported_figure_not_a_main_cell_ratio():
    """The backend reported 0.9377 measured: both surfaces read 94%."""
    contract = _inclusive_main_contract(
        cache_figure=_fig(0.9377, "ratio", "measured")
    )
    detail = read_contract_snapshot(contract)
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert gauge.cache_hit.text == "94%"
    assert gauge.cache_hit.basis == "measured"
    assert (gauge.cache_text, gauge.cache_basis) == ("94%", "measured")

    client, _ = _make_client(contract=contract)
    matrix = _matrix_row(client.get("/").text, "web-0")
    assert _cache_cell(matrix) == (
        '<div class="figure">94% <span class="basis">measured</span></div>'
    )
    assert "48%" not in matrix
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "94%" in cockpit and "measured" in cockpit
    assert "48%" not in cockpit
    # The Spend by origin buckets still sum the main cell as reported.
    spend = _spend_table(client.get("/instances/web-0").text)
    assert "6,866,911" in spend and "6,438,866" in spend
    # The legacy path renders its own reported Cache hit rate element,
    # byte-for-byte unchanged in layout and count.
    legacy = _matrix_row(client.get("/").text, "legacy-0")
    assert legacy.count('<div class="figure">') == matrix.count('<div class="figure">')
    assert _cache_cell(legacy) == (
        '<div class="figure">86% <span class="basis">measured</span></div>'
    )


def test_cache_hit_rate_zero_is_a_value_not_unknown():
    """A usable 0.0 renders 0% measured, never unknown."""
    contract = _inclusive_main_contract(cache_figure=_fig(0.0, "ratio", "measured"))
    detail = read_contract_snapshot(contract)
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert gauge.cache_hit.text == "0%"
    assert gauge.cache_hit.state == "value"
    assert (gauge.cache_text, gauge.cache_basis) == ("0%", "measured")

    client, _ = _make_client(contract=contract)
    assert "0%" in _cache_cell(_matrix_row(client.get("/").text, "web-0"))
    assert "unknown" not in _cache_cell(_matrix_row(client.get("/").text, "web-0"))
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "0%" in cockpit and "unknown" not in cockpit


def test_cache_hit_rate_keeps_the_reported_estimated_basis():
    """An estimated ratio keeps its basis instead of normalizing to measured."""
    contract = _inclusive_main_contract(
        cache_figure=_fig(0.5, "ratio", "estimated")
    )
    detail = read_contract_snapshot(contract)
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert (gauge.cache_hit.text, gauge.cache_hit.basis) == ("50%", "estimated")
    assert (gauge.cache_text, gauge.cache_basis) == ("50%", "estimated")

    client, _ = _make_client(contract=contract)
    cell = _cache_cell(_matrix_row(client.get("/").text, "web-0"))
    assert "50%" in cell and "estimated" in cell
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "50%" in cockpit and "estimated" in cockpit


def test_cache_hit_rate_absent_with_a_main_cell_renders_unknown():
    """No reported figure: unknown/unavailable, never a derived ratio."""
    detail = read_contract_snapshot(_inclusive_main_contract(cache_figure=None))
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert gauge.cache_hit.state == "unknown"
    assert (gauge.cache_text, gauge.cache_basis) == ("unavailable", "")

    client, _ = _make_client(contract=_inclusive_main_contract(cache_figure=None))
    assert _cache_cell(_matrix_row(client.get("/").text, "web-0")) == (
        '<div class="figure">unavailable</div>'
    )
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "unknown" in cockpit and "%" not in cockpit


def test_cache_hit_rate_unavailable_with_a_main_cell_renders_unknown():
    """An explicitly unavailable figure reads like a missing one."""
    unavailable = _fig(None, "ratio", "unavailable", "no cache counters")
    detail = read_contract_snapshot(
        _inclusive_main_contract(cache_figure=unavailable)
    )
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert gauge.cache_hit.state == "unknown"
    assert (gauge.cache_text, gauge.cache_basis) == ("unavailable", "")

    client, _ = _make_client(
        contract=_inclusive_main_contract(cache_figure=unavailable)
    )
    assert _cache_cell(_matrix_row(client.get("/").text, "web-0")) == (
        '<div class="figure">unavailable</div>'
    )
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "unknown" in cockpit and "%" not in cockpit


def test_cache_hit_rate_not_applicable_is_preserved_on_both_surfaces():
    """An explicit not_applicable state is neither unknown nor a percent."""
    na = _fig(None, "ratio", "not_applicable")
    detail = read_contract_snapshot(_inclusive_main_contract(cache_figure=na))
    assert detail is not None and detail.current is not None
    gauge = detail.current.gauge
    assert gauge.cache_hit.state == "na"
    assert (gauge.cache_text, gauge.cache_basis) == ("not applicable", "")

    client, _ = _make_client(contract=_inclusive_main_contract(cache_figure=na))
    assert _cache_cell(_matrix_row(client.get("/").text, "web-0")) == (
        '<div class="figure">not applicable</div>'
    )
    cockpit = _cache_dd(client.get("/instances/web-0").text)
    assert "not applicable" in cockpit and "%" not in cockpit
