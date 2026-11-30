"""Contract Attempt page: header, archive events and manifest (contract major 1).

One contract Attempt has its own page, addressed by its opaque Attempt ID
(URL-encoded) and reached from the Attempt history row: the header comes
from ``attempts show <attempt-id>``, the Attempt's Contract Events come
from the ``events.jsonl`` member (kind ``events``) of its archive, fetched
with ``attempts export <attempt-id> --path <path>``, and the archive
manifest is listed by kind with size and media type. ``native.`` events are
labelled native; the event stream reuses the shared level, event and text
filters with 200-row server paging. Malformed or unknown replies render a
clear message, never an error. Vocabulary: Attempt log, Managed instance.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import tarfile

import pytest
from contract_replay import ReplayProcessRunner
from fake_gateway import FakeGateway
from fastapi.testclient import TestClient

from agent_dashboard.app import create_app
from agent_dashboard.attempt_log import LOG_PAGE_SIZE, filter_events, paginate
from agent_dashboard.collector import run_cycle
from agent_dashboard.config import Settings
from agent_dashboard.contract_actions import (
    ActionMember,
    TimelineAction,
    TIMELINE_PAGE_SIZE,
    build_heuristic_actions,
    build_id_actions,
    manifest_has_action_fields,
    merge_timeline,
)
from agent_dashboard.contract_activity import read_archive_events
from agent_dashboard.contract_attempt import (
    ARTIFACT_PREVIEW_CAP,
    ATTEMPT_ID_MAX_LENGTH,
    CHANGING_MESSAGE,
    ContractArchiveEvent,
    ContractManifestEntry,
    LINK_FIELD_NAMES,
    extract_export_member,
    parse_contract_attempt_export,
    parse_contract_attempts_show,
    parse_contract_events,
    validate_attempt_id_shape,
    validate_contract_attempt_id,
    validate_export_path,
)
from agent_dashboard.contract_history import (
    clear_known_attempt_ids,
    known_attempt_ids,
    remember_attempt_ids,
)
from agent_dashboard.fleet import FleetState
from agent_dashboard.gateway import (
    AGENTCTL_PATH,
    CONTRACT_PATH,
    ControlExec,
    DockerGateway,
    ManagedInstance,
    argv_contract_attempts_export,
    argv_contract_attempts_show,
)


@pytest.fixture(autouse=True)
def _forget_ids():
    clear_known_attempt_ids()
    yield
    clear_known_attempt_ids()


def _package_fixture(name: str) -> dict:
    """One pinned consumer fixture from the agent-operator-contract package."""
    from agent_operator_contract import documents

    return documents.load_fixture(name)


def _reply(name: str) -> tuple[bytes, int]:
    fixture = _package_fixture(name)
    return fixture["stdout"].encode("utf-8"), fixture["exit_code"]


def _error_envelope(code: str, message: str) -> bytes:
    return json.dumps(
        {
            "contract": "1.0",
            "ok": False,
            "error": {"code": code, "message": message, "retryable": False},
        }
    ).encode()


def _summary(
    attempt_id: str = "#41/1",
    issue: int = 41,
    *,
    sealed: bool = True,
    label: str = "Delivered",
    lifecycle: str = "finished",
) -> dict:
    entry: dict = {
        "attempt_id": attempt_id,
        "issue": {"number": issue, "title": f"Issue {issue}"},
        "started_at": "2026-11-06T08:01:10Z",
        "finished_at": "2026-11-06T08:44:52Z",
        "lifecycle_state": lifecycle,
        "attention_required": False,
        "sealed": sealed,
    }
    if sealed:
        entry["sealed_at"] = "2026-11-06T08:45:01Z"
        entry["outcome"] = {"label": label, "native": "delivered", "reason": None}
        entry["delivery"] = {
            "pull_request": {
                "number": 77,
                "url": "https://github.com/example-owner/example-repo/pull/77",
            }
        }
    else:
        entry["sealed_at"] = None
        entry["outcome"] = None
        entry["finished_at"] = None
        entry["delivery"] = None
    return entry


def _manifest(*entries: dict) -> list[dict]:
    return list(entries)


def _events_entry(size: int = 18342) -> dict:
    return {
        "kind": "events",
        "path": "events.jsonl",
        "size": size,
        "media_type": "application/x-ndjson",
        "sha256": "9f2c" + "0" * 60,
    }


def _transcript_entry() -> dict:
    return {
        "kind": "transcript",
        "path": "transcript.jsonl",
        "size": 2210431,
        "media_type": "application/x-ndjson",
        "sha256": "4b1d" + "0" * 60,
    }


def _show_payload(attempt_id: str = "#41/1", *, sealed: bool = True) -> dict:
    return {
        "contract": "1.0",
        "ok": True,
        "result": {
            "attempt": _summary(attempt_id, sealed=sealed),
            "manifest": _manifest(_events_entry(), _transcript_entry()),
        },
    }


def _export_manifest(files: list[dict]) -> dict:
    return {
        "contract": "1.0",
        "attempt": _summary(),
        "files": files,
    }


def _export_tar(manifest: dict, members: dict[str, bytes]) -> bytes:
    """A synthetic ``attempts export`` tar: manifest.json first, then members."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        raw_manifest = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw_manifest)
        tar.addfile(info, io.BytesIO(raw_manifest))
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _event(
    seq: int = 1,
    event: str = "claim_opened",
    *,
    level: str = "info",
    text: str = "claimed",
    extra: dict | None = None,
) -> dict:
    doc: dict = {
        "at": f"2026-11-06T08:0{seq}:10Z",
        "level": level,
        "event": event,
        "text": text,
    }
    if extra:
        doc.update(extra)
    return doc


def _claim(seq: int = 1, attempt_id: str = "#41/1") -> dict:
    return _event(
        seq, "claim_opened", extra={"attempt_id": attempt_id, "issue": 41}
    )


# --- argv pinning ----------------------------------------------------------


def test_attempts_show_argv_pinned():
    assert argv_contract_attempts_show("#41/1") == ["attempts", "show", "#41/1"]


def test_attempts_show_argv_matches_package_fixture():
    fixture = _package_fixture("attempts-show-sealed")
    assert fixture["argv"] == ["--contract", "1", "attempts", "show", "#41/1"]
    assert fixture["exit_code"] == 0
    stdout, _ = _reply("attempts-show-sealed")
    show = parse_contract_attempts_show(stdout, 0, attempt_id="#41/1")
    assert show.ok


def test_attempts_export_argv_pinned():
    assert argv_contract_attempts_export("#41/1", "events.jsonl") == [
        "attempts",
        "export",
        "#41/1",
        "--path",
        "events.jsonl",
    ]


def test_attempts_export_argv_matches_package_error_fixture():
    fixture = _package_fixture("attempts-export-not-found")
    assert fixture["argv"] == ["--contract", "1", "attempts", "export", "#99/9"]
    assert fixture["exit_code"] == 5


def test_attempt_id_shape_refusals_before_argv():
    bad_ids = [
        "-sneaky",
        "--contract",
        "has\nnewline",
        "has\ttab",
        "null\x00byte",
        "del\x7fchar",
        "",
        "x" * (ATTEMPT_ID_MAX_LENGTH + 1),
        None,
        42,
        b"bytes",
    ]
    for bad in bad_ids:
        with pytest.raises(ValueError):
            argv_contract_attempts_show(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            argv_contract_attempts_export(bad, "events.jsonl")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            validate_attempt_id_shape(bad)
    assert ATTEMPT_ID_MAX_LENGTH == 256
    # Spaces are not control characters: an opaque ID may hold them, and the
    # argv list carries them without any shell.
    assert argv_contract_attempts_show("has space") == ["attempts", "show", "has space"]
    assert argv_contract_attempts_show("x" * ATTEMPT_ID_MAX_LENGTH) == [
        "attempts",
        "show",
        "x" * ATTEMPT_ID_MAX_LENGTH,
    ]


def test_export_path_refusals_before_argv():
    for bad in ["", "/absolute", "../up", "a/../../b", "a/..", "../", "a/../.."]:
        with pytest.raises(ValueError):
            argv_contract_attempts_export("#41/1", bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            validate_export_path(bad)
    assert validate_export_path("events.jsonl") == "events.jsonl"


def test_unknown_attempt_id_refused_before_gateway():
    remember_attempt_ids("web-1", ["#41/1"])
    assert validate_contract_attempt_id("#41/1", known_attempt_ids("web-1")) == "#41/1"
    with pytest.raises(ValueError):
        validate_contract_attempt_id("#42/1", known_attempt_ids("web-1"))
    with pytest.raises(ValueError):
        # Shape is checked before membership, so no argv can carry it.
        validate_contract_attempt_id("-x", known_attempt_ids("web-1"))
    assert known_attempt_ids("other") == frozenset()


def test_attempts_show_runs_online_with_15s_default_timeout():
    from agent_operator_contract import client as contract_client

    assert contract_client.timeout_for("attempts-show", None) == 15.0

    seen = {}

    class CapturingRunner:
        async def run(self, argv, *, timeout, timeout_error):
            seen["argv"] = list(argv)
            seen["timeout"] = timeout
            return ControlExec(stdout=b"{}", stderr=b"", returncode=0)

    gateway = DockerGateway(process_runner=CapturingRunner())
    asyncio.run(gateway.contract_attempt_show("abc123", "someone", "#41/1"))
    assert seen["timeout"] == 15.0
    assert seen["argv"] == [
        "docker",
        "exec",
        "--user",
        "someone",
        "abc123",
        AGENTCTL_PATH,
        "--contract",
        "1",
        "attempts",
        "show",
        "#41/1",
    ]


def test_attempts_export_runs_online_with_30s_default_timeout():
    from agent_operator_contract import client as contract_client

    assert contract_client.timeout_for("attempts-export", None) == 30.0

    seen = {}

    class CapturingRunner:
        async def run(self, argv, *, timeout, timeout_error):
            seen["argv"] = list(argv)
            seen["timeout"] = timeout
            return ControlExec(stdout=b"{}", stderr=b"", returncode=0)

    gateway = DockerGateway(process_runner=CapturingRunner())
    asyncio.run(
        gateway.contract_attempt_export("abc123", "someone", "#41/1", "events.jsonl")
    )
    assert seen["timeout"] == 30.0
    assert seen["argv"] == [
        "docker",
        "exec",
        "--user",
        "someone",
        "abc123",
        AGENTCTL_PATH,
        "--contract",
        "1",
        "attempts",
        "export",
        "#41/1",
        "--path",
        "events.jsonl",
    ]


def test_attempts_show_replays_the_pinned_fixture():
    runner = ReplayProcessRunner.from_package(["attempts-show-sealed"])
    gateway = DockerGateway(process_runner=runner)
    exec_result = asyncio.run(
        gateway.contract_attempt_show("abc123", "agent", "#41/1")
    )
    assert exec_result.returncode == 0
    assert runner.remaining == 0
    (call,) = runner.calls
    assert call == [
        "docker",
        "exec",
        "--user",
        "agent",
        "abc123",
        AGENTCTL_PATH,
        "--contract",
        "1",
        "attempts",
        "show",
        "#41/1",
    ]


# --- attempts show parsing -------------------------------------------------


def test_show_sealed_header_and_manifest():
    stdout, code = _reply("attempts-show-sealed")
    show = parse_contract_attempts_show(stdout, code, attempt_id="#41/1")
    assert show.ok and show.error is None and not show.not_found
    assert show.summary is not None
    assert show.summary.attempt_id == "#41/1"
    assert show.summary.issue == 41
    assert show.summary.sealed is True
    assert show.still_changing is False
    assert [entry.kind for entry in show.manifest] == ["events", "transcript"]
    events = next(entry for entry in show.manifest if entry.kind == "events")
    assert events.path == "events.jsonl"
    assert events.size == 18342
    assert events.media_type == "application/x-ndjson"


def test_show_unsealed_marks_still_changing():
    stdout, code = _reply("attempts-show-unsealed")
    show = parse_contract_attempts_show(stdout, code, attempt_id="#42/1")
    assert show.ok
    assert show.summary is not None and show.summary.sealed is False
    assert show.still_changing is True


def test_show_not_found_pins_404():
    stdout = _error_envelope("not_found", "no attempt #99/9 is recorded")
    show = parse_contract_attempts_show(stdout, 5, attempt_id="#99/9")
    assert not show.ok and show.not_found
    assert "#99/9" in (show.error or "")


def test_show_malformed_is_not_recognised():
    for stdout, code in [(b"", 0), (b"not json", 0), (b"{}", 0)]:
        show = parse_contract_attempts_show(stdout, code)
        assert not show.ok and not show.not_found


def test_show_manifest_paths_refused():
    evil = dict(_events_entry())
    for bad_path in ("../escape.jsonl", "/absolute.jsonl"):
        evil["path"] = bad_path
        payload = {
            "contract": "1.0",
            "ok": True,
            "result": {"attempt": _summary(), "manifest": [evil]},
        }
        show = parse_contract_attempts_show(
            json.dumps(payload).encode(), 0, attempt_id="#41/1"
        )
        assert not show.ok


def test_show_manifest_without_events_refused():
    payload = {
        "contract": "1.0",
        "ok": True,
        "result": {"attempt": _summary(), "manifest": [_transcript_entry()]},
    }
    show = parse_contract_attempts_show(
        json.dumps(payload).encode(), 0, attempt_id="#41/1"
    )
    assert not show.ok


# --- archive tar extraction ----------------------------------------------


def _good_tar() -> tuple[bytes, bytes]:
    lines = "\n".join(
        json.dumps(_claim(seq)) for seq in (1, 2, 3)
    ).encode() + b"\n"
    manifest = _export_manifest([_events_entry(size=len(lines)), _transcript_entry()])
    stream = _export_tar(manifest, {"events.jsonl": lines, "transcript.jsonl": b"x"})
    return stream, lines


def test_extract_member_reads_manifest_first_then_member():
    stream, lines = _good_tar()
    data, manifest = extract_export_member(stream, "events.jsonl")
    assert data == lines
    assert manifest["files"][0]["kind"] == "events"


def test_extract_member_refuses_bad_first_member():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in ("events.jsonl", "manifest.json"):
            raw = b"{}" if name.endswith(".json") else b"x"
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    with pytest.raises(ValueError):
        extract_export_member(buf.getvalue(), "events.jsonl")


def test_extract_member_checks_names_against_manifest():
    manifest = _export_manifest([_events_entry(size=1)])
    stream = _export_tar(manifest, {"events.jsonl": b"x", "extra.bin": b"y"})
    with pytest.raises(ValueError):
        extract_export_member(stream, "events.jsonl")


def test_extract_member_refuses_unknown_and_missing_paths():
    manifest = _export_manifest([_events_entry(size=1)])
    stream = _export_tar(manifest, {"events.jsonl": b"x"})
    with pytest.raises(ValueError):
        extract_export_member(stream, "transcript.jsonl")
    with pytest.raises(ValueError):
        extract_export_member(stream, "../escape.jsonl")
    with pytest.raises(ValueError):
        extract_export_member(b"not a tar", "events.jsonl")
    with pytest.raises(ValueError):
        extract_export_member(b"", "events.jsonl")


def test_extract_member_refuses_manifest_with_bad_paths():
    evil = dict(_events_entry(size=1))
    evil["path"] = "../escape.jsonl"
    manifest = _export_manifest([evil])
    stream = _export_tar(manifest, {"events.jsonl": b"x"})
    with pytest.raises(ValueError):
        extract_export_member(stream, "events.jsonl")


def test_export_nonzero_after_streaming_discards_output():
    stream, _ = _good_tar()
    export = parse_contract_attempt_export(
        stream, 1, attempt_id="#41/1", wanted="events.jsonl"
    )
    assert not export.ok and not export.not_found and export.data is None
    assert "discarded" in (export.error or "")


def test_export_not_found_without_streaming_pins_404():
    export = parse_contract_attempt_export(
        _error_envelope("not_found", "no attempt #99/9 is recorded"),
        5,
        attempt_id="#99/9",
        wanted="events.jsonl",
    )
    assert not export.ok and export.not_found and export.data is None


def test_export_ok_returns_member_bytes():
    stream, lines = _good_tar()
    export = parse_contract_attempt_export(
        stream, 0, attempt_id="#41/1", wanted="events.jsonl"
    )
    assert export.ok and export.data == lines


# --- archive events parsing ----------------------------------------------


def test_parse_events_marks_native_and_levels():
    lines = b"\n".join(
        [
            json.dumps(_claim(1)).encode(),
            json.dumps(
                _event(2, "native.phase_tick", level="debug", text="tick")
            ).encode(),
            json.dumps(
                _event(
                    3,
                    "sealed",
                    level="warning",
                    text="sealed now",
                    extra={"attempt_id": "#41/1"},
                )
            ).encode(),
            b"not json",
            json.dumps({"at": "bad", "level": "info", "event": "x", "text": "y"}).encode(),
        ]
    ) + b"\n"
    parsed = parse_contract_events(lines)
    assert parsed.ok
    assert parsed.unreadable == 2
    assert [ev.seq for ev in parsed.events] == [1, 2, 3]
    by_seq = {ev.seq: ev for ev in parsed.events}
    assert by_seq[1].event == "claim_opened" and not by_seq[1].is_native
    assert by_seq[1].time_text == "08:01:10"
    assert by_seq[2].is_native and by_seq[2].detail == "tick"
    assert by_seq[2].level_known is False
    assert by_seq[3].level_known is True


def test_parse_events_empty_or_garbage_is_not_recognised():
    assert not parse_contract_events(b"").ok
    assert not parse_contract_events(b"\n  \n").ok
    assert not parse_contract_events(b"\xff\xfe binary").ok


def test_archive_events_reuse_shared_filters_and_200_row_paging():
    assert LOG_PAGE_SIZE == 200
    rows = tuple(
        ContractArchiveEvent(
            seq=number,
            timestamp_text="2026-11-06T08:01:10Z",
            time_text="08:01:10",
            level="info" if number % 2 else "warning",
            level_known=True,
            event="claim_opened" if number % 3 else "sealed",
            detail=f"row {number}",
            is_native=False,
        )
        for number in range(1, 251)
    )
    assert len(filter_events(rows, level="info")) == 125
    assert len(filter_events(rows, event="sealed")) == 83
    assert len(filter_events(rows, q="row 7")) == 11
    page, number, pages = paginate(rows, "2")
    assert (number, pages) == (2, 2)
    assert [ev.seq for ev in page] == list(range(201, 251))


# --- Attempt page over HTTP ----------------------------------------------


def _status_result(name: str = "status-idle") -> dict:
    return json.loads(_package_fixture(name)["stdout"])["result"]


def make_attempt_client(
    attempt_id: str = "#41/1",
    *,
    instance: str = "web-1",
    state: str = "running",
    exec_user: str = "agent",
    show: ControlExec | Exception | None = None,
    export: ControlExec | Exception | None = None,
    remember: bool = True,
) -> tuple[TestClient, FakeGateway]:
    """A client with one contract instance and scripted show/export replies."""
    container_id = "abc123"
    fleet_state = FleetState()
    rows = [
        ManagedInstance(
            instance,
            container_id,
            state,
            path=CONTRACT_PATH,
            instance=instance,
            exec_user=exec_user,
        )
    ]
    gateway = FakeGateway(rows)
    gateway.set_contract_snapshot(container_id, _status_result())
    asyncio.run(run_cycle(fleet_state, gateway, now=1000.0))
    if remember:
        remember_attempt_ids(instance, [attempt_id])
    if show is not None:
        if isinstance(show, Exception):
            gateway.set_contract_attempt_show(container_id, attempt_id, show)
        else:
            gateway.set_contract_attempt_show(container_id, attempt_id, show)
    if export is not None:
        gateway.set_contract_attempt_export(
            container_id, attempt_id, "events.jsonl", export
        )
    app = create_app(
        state=fleet_state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    return TestClient(app, base_url="http://localhost"), gateway


def _scripted_page(
    attempt_id: str = "#41/1", *, sealed: bool = True
) -> tuple[ControlExec, ControlExec]:
    stream, _ = _good_tar()
    return (
        ControlExec(
            stdout=json.dumps(_show_payload(attempt_id, sealed=sealed)).encode(),
            stderr=b"",
            returncode=0,
        ),
        ControlExec(stdout=stream, stderr=b"", returncode=0),
    )


def test_history_row_links_to_the_attempt_page():
    client, gateway = make_attempt_client(remember=False)
    payload = {
        "contract": "1.0",
        "ok": True,
        "result": {"attempts": [_summary("#41/1")], "next_cursor": None},
    }
    gateway.set_contract_attempts("abc123", {None: payload})
    body = client.get("/instances/web-1/history?preset=all").text
    assert "/instances/web-1/attempt/%2341%2F1" in body


def test_attempt_page_shows_header_events_and_manifest():
    show, export = _scripted_page()
    client, gateway = make_attempt_client(show=show, export=export)
    response = client.get("/instances/web-1/attempt/%2341%2F1")
    assert response.status_code == 200
    body = response.text
    # Header from ``attempts show``.
    assert "Attempt #41/1" in body
    assert "#41" in body and "Issue 41" in body
    assert "2026-11-06T08:01:10Z" in body
    assert "Delivered" in body
    assert "sealed" in body
    assert "still changing" not in body
    # Manifest listed by kind with size and media type.
    assert "events.jsonl" in body
    assert "transcript.jsonl" in body
    assert "application/x-ndjson" in body
    # Archive events with the shared filters and paging.
    assert "claim_opened" in body
    assert 'name="level"' in body and 'name="event"' in body
    assert 'name="q"' in body
    assert "page 1/1, 3 rows, 3 events" in body
    # The pinned argv ran once per operation (the fallback transcript read
    # follows the events read when no event names an Evidence file).
    assert gateway.contract_show_calls == [("abc123", "agent", "#41/1")]
    assert gateway.contract_export_calls == [
        ("abc123", "agent", "#41/1", "events.jsonl"),
        ("abc123", "agent", "#41/1", "transcript.jsonl"),
    ]
    assert gateway.contract_argvs == [
        [
            "docker",
            "exec",
            "--user",
            "agent",
            "abc123",
            AGENTCTL_PATH,
            "--contract",
            "1",
            "attempts",
            "show",
            "#41/1",
        ],
        [
            "docker",
            "exec",
            "--user",
            "agent",
            "abc123",
            AGENTCTL_PATH,
            "--contract",
            "1",
            "attempts",
            "export",
            "#41/1",
            "--path",
            "events.jsonl",
        ],
        [
            "docker",
            "exec",
            "--user",
            "agent",
            "abc123",
            AGENTCTL_PATH,
            "--contract",
            "1",
            "attempts",
            "export",
            "#41/1",
            "--path",
            "transcript.jsonl",
        ],
    ]


def test_attempt_page_marks_unsealed_still_changing():
    show, export = _scripted_page(sealed=False)
    client, _ = make_attempt_client(show=show, export=export)
    body = client.get("/instances/web-1/attempt/%2341%2F1").text
    assert "open" in body
    assert "still changing" in body


def test_attempt_page_labels_native_events():
    lines = (
        json.dumps(_claim(1)).encode()
        + b"\n"
        + json.dumps(_event(2, "native.tick", level="debug", text="tick")).encode()
        + b"\n"
    )
    manifest = _export_manifest([_events_entry(size=len(lines))])
    stream = _export_tar(manifest, {"events.jsonl": lines})
    show = ControlExec(
        stdout=json.dumps(_show_payload()).encode(), stderr=b"", returncode=0
    )
    client, _ = make_attempt_client(
        show=show, export=ControlExec(stdout=stream, stderr=b"", returncode=0)
    )
    body = client.get("/instances/web-1/attempt/%2341%2F1").text
    assert "native.tick" in body
    assert "native-tag" in body and ">native<" in body


def test_attempt_page_filters_and_paging():
    lines = b"\n".join(
        json.dumps(
            _event(
                seq,
                "claim_opened" if seq % 2 else "sealed",
                level="info" if seq % 2 else "warning",
                text=f"row {seq}",
                extra=(
                    {"attempt_id": "#41/1", "issue": 41}
                    if seq % 2
                    else {"attempt_id": "#41/1"}
                ),
            )
        ).encode()
        for seq in range(1, 6)
    ) + b"\n"
    manifest = _export_manifest([_events_entry(size=len(lines))])
    stream = _export_tar(manifest, {"events.jsonl": lines})
    show = ControlExec(
        stdout=json.dumps(_show_payload()).encode(), stderr=b"", returncode=0
    )
    client, _ = make_attempt_client(
        show=show, export=ControlExec(stdout=stream, stderr=b"", returncode=0)
    )
    assert "row 2" in client.get(
        "/instances/web-1/attempt/%2341%2F1?level=warning"
    ).text
    assert "row 1" not in client.get(
        "/instances/web-1/attempt/%2341%2F1?level=warning"
    ).text
    assert "<td>sealed</td>" in client.get(
        "/instances/web-1/attempt/%2341%2F1?event=sealed"
    ).text
    # The filter select still lists every observed name; only rows narrow.
    assert "<td>claim_opened</td>" not in client.get(
        "/instances/web-1/attempt/%2341%2F1?event=sealed"
    ).text
    assert "row 3" in client.get("/instances/web-1/attempt/%2341%2F1?q=row+3").text
    assert "row 4" not in client.get("/instances/web-1/attempt/%2341%2F1?q=row+3").text


def test_attempt_page_reached_from_history_lists_then_shows():
    """The history visit remembers the ID, so the linked page resolves."""
    from agent_dashboard.contract_history import remember_attempt_ids as _remember

    fleet_state = FleetState()
    rows = [
        ManagedInstance(
            "web-1", "abc123", "running", path=CONTRACT_PATH,
            instance="web-1", exec_user="agent",
        )
    ]
    gateway = FakeGateway(rows)
    gateway.set_contract_snapshot("abc123", _status_result())
    asyncio.run(run_cycle(fleet_state, gateway, now=1000.0))
    show, export = _scripted_page()
    gateway.set_contract_attempt_show("abc123", "#41/1", show)
    gateway.set_contract_attempt_export("abc123", "#41/1", "events.jsonl", export)
    payload = {
        "contract": "1.0",
        "ok": True,
        "result": {"attempts": [_summary("#41/1")], "next_cursor": None},
    }
    gateway.set_contract_attempts("abc123", {None: payload})
    app = create_app(
        state=fleet_state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    history = client.get("/instances/web-1/history?preset=all").text
    assert "/instances/web-1/attempt/%2341%2F1" in history
    assert _remember is not None and "#41/1" in known_attempt_ids("web-1")
    assert client.get("/instances/web-1/attempt/%2341%2F1").status_code == 200


# --- refusal paths -------------------------------------------------------


def test_unknown_attempt_id_answers_404_without_gateway_calls():
    show, export = _scripted_page()
    client, gateway = make_attempt_client(show=show, export=export)
    response = client.get("/instances/web-1/attempt/%2342%2F9")
    assert response.status_code == 404
    assert "Unknown Attempt" in response.text
    assert gateway.contract_show_calls == []
    assert gateway.contract_export_calls == []


def test_invalid_attempt_id_answers_404_without_gateway_calls():
    client, gateway = make_attempt_client()
    for raw in ("-sneaky", "has%0Anewline", "x" * (ATTEMPT_ID_MAX_LENGTH + 1)):
        response = client.get(f"/instances/web-1/attempt/{raw}")
        assert response.status_code == 404
    assert gateway.contract_show_calls == []


def test_attempt_page_on_unsupported_instance_answers_404():
    from agent_dashboard.gateway import UNSUPPORTED_NO_CONTRACT_LABEL

    fleet_state = FleetState()
    rows = [
        ManagedInstance(
            "old-1",
            "def456",
            "running",
            note=UNSUPPORTED_NO_CONTRACT_LABEL,
        )
    ]
    gateway = FakeGateway(rows)
    asyncio.run(run_cycle(fleet_state, gateway, now=1000.0))
    app = create_app(
        state=fleet_state,
        settings=Settings(poll_interval=5.0),
        gateway=gateway,
        start_poller=False,
    )
    client = TestClient(app, base_url="http://localhost")
    # The role-label-only row is never polled: the direct URL 404s with no
    # gateway calls.
    assert gateway.contract_calls == []
    response = client.get("/instances/old-1/attempt/%2341%2F1")
    assert response.status_code == 404
    assert "not a readable contract instance" in response.text
    assert gateway.contract_calls == []
    assert gateway.contract_show_calls == []
    assert gateway.contract_export_calls == []


def test_direct_legacy_style_attempt_urls_answer_404_without_gateway_calls():
    show, export = _scripted_page()
    client, gateway = make_attempt_client(show=show, export=export)
    # Legacy attempt/history paths were never separate routes: direct URLs
    # 404 without any gateway call, while the contract route serves.
    for raw in (
        "/instances/web-1/attempts/42/2026-11-06T08-50-00Z",
        "/instances/web-1/attempts/42/2026-11-06T08-50-00Z/progress",
    ):
        response = client.get(raw)
        assert response.status_code == 404
    assert gateway.contract_show_calls == []
    assert gateway.contract_export_calls == []
    assert client.get("/instances/web-1/attempt/%2341%2F1").status_code == 200


def test_attempt_page_unknown_instance_answers_404():
    client, _ = make_attempt_client()
    response = client.get("/instances/gone/attempt/%2341%2F1")
    assert response.status_code == 404
    assert "Unknown Managed instance" in response.text


def test_attempt_page_not_running_or_missing_user_is_a_banner():
    from agent_dashboard.gateway import OfflineInspect, OfflineMount

    show, export = _scripted_page()
    client, gateway = make_attempt_client(
        instance="down-1", state="exited", show=show, export=export
    )
    image = "sha256:" + "ab" * 32
    gateway.set_inspect(
        "abc123",
        OfflineInspect(
            running=False,
            finished_at="2026-11-06T09:58:12.123456789Z",
            image=image,
            mounts=(OfflineMount("data-vol", "/data"),),
        ),
    )
    gateway.set_offline_attempt_show(image, "#41/1", show)
    gateway.set_offline_attempt_export(image, "#41/1", "events.jsonl", export)
    response = client.get("/instances/down-1/attempt/%2341%2F1")
    assert response.status_code == 200
    body = response.text
    assert "Attempt #41/1" in body
    assert "Delivered" in body
    assert "claim_opened" in body
    assert gateway.offline_show_calls != []
    assert gateway.offline_export_calls != []
    assert gateway.contract_show_calls == []
    assert gateway.contract_export_calls == []
    client, _ = make_attempt_client(
        instance="nouser-1", exec_user="", show=show, export=export
    )
    response = client.get("/instances/nouser-1/attempt/%2341%2F1")
    assert response.status_code == 200
    assert "exec user is missing" in response.text


def test_show_not_found_answers_404():
    client, _ = make_attempt_client(
        show=ControlExec(
            stdout=_error_envelope("not_found", "no attempt #41/1 is recorded"),
            stderr=b"",
            returncode=5,
        )
    )
    response = client.get("/instances/web-1/attempt/%2341%2F1")
    assert response.status_code == 404
    assert "was not found" in response.text


def test_show_gateway_error_is_a_banner():
    from agent_dashboard.gateway import GatewayError

    client, _ = make_attempt_client(show=GatewayError("boom"))
    response = client.get("/instances/web-1/attempt/%2341%2F1")
    assert response.status_code == 200
    assert "Could not read the Attempt" in response.text


def test_torn_export_keeps_header_with_events_error():
    show, _ = _scripted_page()
    stream, _ = _good_tar()
    client, _ = make_attempt_client(
        show=show,
        export=ControlExec(stdout=stream, stderr=b"", returncode=1),
    )
    response = client.get("/instances/web-1/attempt/%2341%2F1")
    assert response.status_code == 200
    body = response.text
    assert "Attempt #41/1" in body
    assert "discarded" in body


# --- 1.2 action timeline: pinned package fixture, verbatim ------------------


def _pinned_tool_calls_stdout() -> bytes:
    """The pinned 1.2 ``attempts-show-tool-calls`` fixture, never copied."""
    from agent_operator_contract import documents

    fixture = documents.load_fixture("attempts-show-tool-calls")
    assert fixture["exit_code"] == 0
    return fixture["stdout"].encode()


def _pinned_tool_calls_show(attempt_id: str = "#43/1") -> ControlExec:
    """The pinned 1.2 show as a scripted exec (hashes stay the fixture's)."""
    return ControlExec(stdout=_pinned_tool_calls_stdout(), stderr=b"", returncode=0)


def _events_tar(lines: bytes) -> bytes:
    """An export tar whose own manifest lists one ``events.jsonl`` member."""
    manifest = _export_manifest([_events_entry(size=len(lines))])
    return _export_tar(manifest, {"events.jsonl": lines})


def _contract_claim(seq: int, text: str = "claim opened implement#43/1") -> bytes:
    minute, second = divmod(seq, 60)
    return (
        json.dumps(
            {
                "at": f"2026-11-21T09:{minute:02d}:{second:02d}Z",
                "attempt_id": "#43/1",
                "issue": 43,
                "event": "claim_opened",
                "level": "info",
                "text": text,
            }
        ).encode()
        + b"\n"
    )


def _pinned_page(attempt_id: str = "#43/1") -> tuple[TestClient, FakeGateway]:
    """The Attempt page for the pinned 1.2 fixture plus two claim events."""
    lines = _contract_claim(1) + _contract_claim(2)
    return make_attempt_client(
        attempt_id,
        show=_pinned_tool_calls_show(attempt_id),
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )


def test_pinned_fixture_carries_action_fields_and_validates():
    show = parse_contract_attempts_show(
        _pinned_tool_calls_stdout(), 0, attempt_id="#43/1"
    )
    assert show.ok and not show.manifest_warnings
    assert manifest_has_action_fields(show.manifest)
    assert [entry.kind for entry in show.manifest].count("tool_call") == 3


def test_id_timeline_pairs_exactly_without_a_heuristic_note():
    client, _ = _pinned_page()
    body = client.get("/instances/web-1/attempt/%2343%2F1").text
    # Five action rows: two exact pairs, two model outputs, one lone call.
    assert body.count(">open call<") == 3
    assert body.count(">open result<") == 2
    assert "paired by order" not in body
    # Tool, conversation and origin tags travel on the action row.
    assert "Read" in body and "Grep" in body and "Bash" in body
    assert "[main]" in body and "[subagent-1]" in body
    # Contract Events are preserved beside the actions.
    assert "claim_opened" in body
    assert "page 1/1, 7 rows, 2 events" in body
    # The manifest panel is collapsed to the files no action refers to.
    assert "<details>" in body
    assert "Files no action refers to (1 of 8)" in body


def test_manifest_download_serves_the_complete_show_manifest():
    client, _ = _pinned_page()
    response = client.get("/instances/web-1/attempt/%2343%2F1/manifest")
    assert response.status_code == 200
    doc = json.loads(response.content)
    assert [entry["kind"] for entry in doc["files"]].count("tool_call") == 3
    assert len(doc["files"]) == 8
    paired = next(
        entry for entry in doc["files"] if entry.get("call_id") == "toolu_01"
    )
    assert paired["tool"] == "Read"


def test_id_timeline_filters_match_actions_and_page_together():
    client, _ = _pinned_page()
    body = client.get("/instances/web-1/attempt/%2343%2F1?q=grep").text
    assert "Grep" in body
    assert "page 1/1, 7 rows" not in body
    # The filter select still lists every observed name; only rows narrow.
    assert "<td>claim_opened</td>" not in body


def test_id_timeline_level_and_event_filters_apply_to_action_rows():
    client, _ = _pinned_page()
    base = "/instances/web-1/attempt/%2343%2F1"
    # Action rows read as INFO rows named by their artifact kinds.
    body = client.get(f"{base}?event=tool_call").text
    assert body.count(">open call<") == 3
    assert "<td>claim_opened</td>" not in body
    assert "page 1/1, 3 rows, 2 events" in body
    assert "Showing 3 of 7 rows matching the current filters." in body
    # The event select offers the action kinds next to the event names.
    assert 'value="model_output"' in body
    # No action is a warning, and the events here are info too.
    body = client.get(f"{base}?level=warning").text
    assert ">open call<" not in body
    assert "Showing 0 of 7 rows matching the current filters." in body
    body = client.get(f"{base}?level=info").text
    assert body.count(">open call<") == 3
    assert "Showing 7 of 7 rows matching the current filters." in body


def test_duplicated_call_id_is_marked_ambiguous_after_quarantine():
    payload = json.loads(_pinned_tool_calls_stdout())
    manifest = payload["result"]["manifest"]
    duplicate = dict(next(e for e in manifest if e.get("call_id") == "toolu_03"))
    duplicate.update(
        at="2026-11-21T09:04:00Z",
        path="artifacts/0008_tool_call.json",
        sha256="d2" + "0" * 62,
    )
    manifest.append(duplicate)
    show = parse_contract_attempts_show(
        json.dumps(payload).encode(), 0, attempt_id="#43/1"
    )
    assert show.ok
    assert any("toolu_03" in warning for warning in show.manifest_warnings)
    calls = [
        e
        for e in show.manifest
        if e.path.endswith(("0007_tool_call.json", "0008_tool_call.json"))
    ]
    assert [(e.call_id, e.call_id_ambiguous) for e in calls] == [
        (None, True),
        (None, True),
    ]
    from agent_dashboard.contract_activity import find_manifest_activity

    actions, _ = build_id_actions(show.manifest)
    activity = find_manifest_activity(actions)
    assert activity.state == "model"
    assert activity.current == ()


def test_contract_predates_action_fields_only_for_1x_below_1_2():
    from agent_dashboard.contract_attempt import contract_predates_action_fields

    assert contract_predates_action_fields("1.0")
    assert contract_predates_action_fields("1.1")
    for value in ("1.2", "1.10", "2.0", "", "x", None, 1.1):
        assert not contract_predates_action_fields(value)


# --- action model units ----------------------------------------------------


def _entry(
    kind: str,
    path: str,
    index: int,
    *,
    at: str | None = None,
    call_id: str | None = None,
    tool: str | None = None,
    conversation: str | None = None,
) -> ContractManifestEntry:
    return ContractManifestEntry(
        kind=kind,
        path=path,
        size=10,
        media_type="application/json",
        sha256="ab" * 32,
        size_text="10 B",
        at=at,
        call_id=call_id,
        tool=tool,
        conversation=conversation,
        index=index,
    )


def test_only_action_kinds_switch_the_timeline_on():
    assert not manifest_has_action_fields(
        [_entry("transcript", "transcript.jsonl", 0, at="2026-11-21T09:00:00Z")]
    )
    assert manifest_has_action_fields(
        [_entry("tool_call", "a.json", 0, call_id="c1")]
    )


def test_duplicate_and_unmatched_ids_stay_separate():
    entries = (
        _entry("tool_call", "a.json", 0, call_id="dup", tool="Bash",
               at="2026-11-21T09:00:01Z"),
        _entry("tool_call", "b.json", 1, call_id="dup", tool="Bash",
               at="2026-11-21T09:00:02Z"),
        _entry("tool_result", "c.json", 2, call_id="dup", tool="Bash",
               at="2026-11-21T09:00:03Z"),
        _entry("tool_result", "d.json", 3, call_id="lone", tool="Bash",
               at="2026-11-21T09:00:04Z"),
        _entry("model_output", "e.json", 4, at="2026-11-21T09:00:05Z"),
    )
    actions, referenced = build_id_actions(entries)
    # Ambiguous IDs never pair: two lone calls, two lone results, one output.
    assert len(actions) == 5
    assert sum(1 for action in actions if action.paired_exact) == 0
    assert sum(1 for action in actions if action.output is not None) == 1
    assert referenced == frozenset({"a.json", "b.json", "c.json", "d.json", "e.json"})


def test_events_sort_before_actions_at_a_tie_and_undated_go_last():
    event = ContractArchiveEvent(
        seq=7,
        timestamp_text="2026-11-21T09:00:05Z",
        time_text="09:00:05",
        level="info",
        level_known=True,
        event="claim_opened",
        detail="claim",
    )
    dated = _entry(
        "tool_call", "a.json", 0, call_id="c1", at="2026-11-21T09:00:05Z"
    )
    undated = _entry("tool_result", "b.json", 1, call_id="c2")
    actions, _ = build_id_actions((dated, undated))
    merged = merge_timeline((event,), actions)
    assert [row.kind for row in merged] == ["event", "action", "action"]
    assert merged[0].event is event
    assert merged[1].action is not None and merged[1].action.call is not None
    # The undated action sorts last without implying chronology.
    assert merged[2].action is not None and merged[2].action.result is not None


def test_empty_call_ids_and_multiple_outputs_stay_separate():
    entries = (
        _entry("tool_call", "a.json", 0, call_id="", tool="Bash",
               at="2026-11-21T09:00:01Z"),
        _entry("tool_result", "b.json", 1, call_id="", tool="Bash",
               at="2026-11-21T09:00:02Z"),
        _entry("model_output", "c.json", 2, at="2026-11-21T09:00:03Z"),
        _entry("model_output", "d.json", 3, at="2026-11-21T09:00:04Z"),
    )
    actions, referenced = build_id_actions(entries)
    # Empty IDs never pair; every model output is its own row.
    assert len(actions) == 4
    assert sum(1 for action in actions if action.paired_exact) == 0
    assert sum(1 for action in actions if action.output is not None) == 2
    assert len(referenced) == 4


def test_action_timestamp_prefers_call_then_result():
    call_dated = _entry(
        "tool_call", "a.json", 0, call_id="c1", tool="Bash",
        at="2026-11-21T09:00:01Z",
    )
    result_dated = _entry(
        "tool_result", "b.json", 1, call_id="c1", tool="Bash",
        at="2026-11-21T09:00:09Z",
    )
    (paired,) = [
        action
        for action in build_id_actions((call_dated, result_dated))[0]
        if action.paired_exact
    ]
    assert paired.timestamp_text == "2026-11-21T09:00:01Z"
    lone_result = _entry(
        "tool_result", "c.json", 2, at="2026-11-21T09:00:05Z"
    )
    (solo,) = build_id_actions((lone_result,))[0]
    assert solo.timestamp_text == "2026-11-21T09:00:05Z"


def test_undated_and_invalid_timestamps_sort_last_in_order():
    event = ContractArchiveEvent(
        seq=1,
        timestamp_text="not a timestamp",
        time_text="not a timestamp",
        level="info",
        level_known=True,
        event="claim_opened",
        detail="claim",
    )
    early = _entry(
        "tool_call", "a.json", 5, call_id="c1",
        at="2026-11-21T11:00:05+02:00",  # 09:00:05Z after normalization
    )
    late = _entry(
        "tool_result", "b.json", 3, call_id="",
        at="2026-11-21T09:00:05Z",
    )
    invalid = _entry(
        "tool_call", "c.json", 1, call_id="c9", at="also not a timestamp"
    )
    actions, _ = build_id_actions((early, late, invalid))
    merged = merge_timeline((event,), actions)
    # Offsets normalize to UTC (tie at 09:00:05Z, manifest index breaks it);
    # undated rows sort last with events before actions.
    assert [row.kind for row in merged] == ["action", "action", "event", "action"]
    assert [row.action.order for row in merged[:2] if row.action] == [3, 5]
    assert merged[2].kind == "event"
    assert merged[3].action is not None and merged[3].action.order == 1


def test_heuristic_pairs_carry_the_order_note():
    from agent_dashboard.attempt_log import read_log_event

    rows = (
        read_log_event(
            {
                "timestamp": "2026-11-06T09:00:02Z",
                "level": "INFO",
                "event": "tool_call",
                "detail": "Bash [main] -> 0002_tool_call.json",
            },
            1,
        ),
        read_log_event(
            {
                "timestamp": "2026-11-06T09:00:03Z",
                "level": "INFO",
                "event": "tool_result",
                "detail": "Bash [main] -> 0003_tool_result.json",
            },
            2,
        ),
    )
    actions, referenced = build_heuristic_actions(rows, {})
    assert len(actions) == 1
    assert actions[0].heuristic is True
    assert referenced == frozenset({"0002_tool_call.json", "0003_tool_result.json"})


# --- paging, downloads, slot isolation -------------------------------------


def _big_show(pair_count: int, event_count: int) -> dict:
    """A 1.2 show with ``pair_count`` exact pairs (hashes are format-only)."""
    manifest = [
        {
            "kind": "events",
            "path": "events.jsonl",
            "size": 10,
            "media_type": "application/x-ndjson",
            "sha256": "aa" * 32,
        }
    ]
    for number in range(pair_count):
        stamp = f"2026-11-21T09:{number // 60:02d}:{number % 60:02d}Z"
        manifest.append(
            {
                "kind": "tool_call",
                "path": f"artifacts/{number:04d}_tool_call.json",
                "size": 10,
                "media_type": "application/json",
                "sha256": "bb" * 32,
                "at": stamp,
                "call_id": f"toolu_{number:04d}",
                "tool": "Bash",
                "origin": "main",
                "conversation": "main",
            }
        )
        manifest.append(
            {
                "kind": "tool_result",
                "path": f"artifacts/{number:04d}_tool_result.json",
                "size": 10,
                "media_type": "application/json",
                "sha256": "cc" * 32,
                "at": stamp,
                "call_id": f"toolu_{number:04d}",
                "tool": "Bash",
                "origin": "main",
                "conversation": "main",
            }
        )
    return {
        "contract": "1.2",
        "ok": True,
        "result": {"attempt": _summary("#43/1"), "manifest": manifest},
    }


def test_timeline_pages_the_merged_rows_at_200():
    assert TIMELINE_PAGE_SIZE == 200
    pair_count, event_count = 150, 100
    payload = _big_show(pair_count, event_count)
    lines = b"".join(_contract_claim(seq) for seq in range(1, event_count + 1))
    show = ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )
    client, _ = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    total = pair_count + event_count
    first = client.get("/instances/web-1/attempt/%2343%2F1").text
    assert f"page 1/2, {total} rows, {event_count} events" in first
    second = client.get("/instances/web-1/attempt/%2343%2F1?page=2").text
    assert f"page 2/2, {total} rows, {event_count} events" in second


def _show_with_real_hashes(
    members: dict[str, bytes], *, sealed: bool = True
) -> ControlExec:
    """The pinned 1.2 show with true size/sha for ``members`` (previews)."""
    from agent_operator_contract import documents

    result = copy.deepcopy(
        json.loads(documents.load_fixture("attempts-show-tool-calls")["stdout"])[
            "result"
        ]
    )
    result["attempt"]["attempt_id"] = "#43/1"
    result["attempt"]["sealed"] = sealed
    result["attempt"]["sealed_at"] = (
        "2026-11-21T09:04:20Z" if sealed else None
    )
    for entry in result["manifest"]:
        if entry["path"] in members:
            data = members[entry["path"]]
            entry["size"] = len(data)
            entry["sha256"] = hashlib.sha256(data).hexdigest()
    envelope = {"contract": "1.2", "ok": True, "result": result}
    return ControlExec(
        stdout=json.dumps(envelope).encode(), stderr=b"", returncode=0
    )


def _member_tar(path: str, data: bytes) -> bytes:
    manifest = {
        "contract": "1.2",
        "attempt": _summary("#43/1"),
        "files": [
            {
                "kind": "tool_call",
                "path": path,
                "size": len(data),
                "media_type": "application/json",
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
    }
    return _export_tar(manifest, {path: data})


def _fragment_url(attempt: str, path: str) -> str:
    from urllib.parse import quote

    return (
        f"/instances/web-1/attempt/{quote(attempt, safe='')}"
        f"/artifact?path={quote(path, safe='')}"
    )


def test_artifact_preview_verifies_and_caps_at_256kib():
    call = json.dumps({"command": "uv run pytest -q"}).encode()
    big = b"x" * (ARTIFACT_PREVIEW_CAP + 100)
    show = _show_with_real_hashes(
        {
            "artifacts/0001_tool_call.json": call,
            "artifacts/0002_tool_result.json": big,
        }
    )
    lines = _contract_claim(1)
    client, gateway = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    gateway.set_contract_attempt_export(
        "abc123",
        "#43/1",
        "artifacts/0001_tool_call.json",
        ControlExec(
            stdout=_member_tar("artifacts/0001_tool_call.json", call),
            stderr=b"",
            returncode=0,
        ),
    )
    gateway.set_contract_attempt_export(
        "abc123",
        "#43/1",
        "artifacts/0002_tool_result.json",
        ControlExec(
            stdout=_member_tar("artifacts/0002_tool_result.json", big),
            stderr=b"",
            returncode=0,
        ),
    )
    preview = client.get(_fragment_url("#43/1", "artifacts/0001_tool_call.json"))
    assert preview.status_code == 200
    assert "uv run pytest -q" in preview.text
    assert "Verified against the archive manifest sha256." in preview.text
    capped = client.get(_fragment_url("#43/1", "artifacts/0002_tool_result.json"))
    assert capped.status_code == 200
    assert "truncated at 256 KiB" in capped.text
    assert f"{len(big)} B total" in capped.text


def test_one_slot_failure_leaves_its_sibling_intact():
    call = json.dumps({"command": "uv run pytest -q"}).encode()
    show = _show_with_real_hashes(
        {
            "artifacts/0001_tool_call.json": call,
            # The result entry keeps the fixture's placeholder hash, so any
            # bytes for it fail verification on this sealed archive.
            "artifacts/0002_tool_result.json": b"whatever the producer wrote",
        },
        sealed=True,
    )
    lines = _contract_claim(1)
    client, gateway = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    gateway.set_contract_attempt_export(
        "abc123",
        "#43/1",
        "artifacts/0001_tool_call.json",
        ControlExec(
            stdout=_member_tar("artifacts/0001_tool_call.json", call),
            stderr=b"",
            returncode=0,
        ),
    )
    wrong = b'{"stdout": "torn"}'
    gateway.set_contract_attempt_export(
        "abc123",
        "#43/1",
        "artifacts/0002_tool_result.json",
        ControlExec(
            stdout=_member_tar("artifacts/0002_tool_result.json", wrong),
            stderr=b"",
            returncode=0,
        ),
    )
    good = client.get(_fragment_url("#43/1", "artifacts/0001_tool_call.json"))
    assert good.status_code == 200
    assert "uv run pytest -q" in good.text
    bad = client.get(_fragment_url("#43/1", "artifacts/0002_tool_result.json"))
    assert bad.status_code == 200
    assert "does not match the sealed archive" in bad.text


def test_unsealed_mismatch_reports_the_archive_is_still_changing():
    call = json.dumps({"command": "uv run pytest -q"}).encode()
    show = _show_with_real_hashes(
        {
            "artifacts/0001_tool_call.json": call,
            "artifacts/0002_tool_result.json": b"whatever the producer wrote",
        },
        sealed=False,
    )
    lines = _contract_claim(1)
    client, gateway = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    wrong = b'{"stdout": "torn"}'
    gateway.set_contract_attempt_export(
        "abc123",
        "#43/1",
        "artifacts/0002_tool_result.json",
        ControlExec(
            stdout=_member_tar("artifacts/0002_tool_result.json", wrong),
            stderr=b"",
            returncode=0,
        ),
    )
    bad = client.get(_fragment_url("#43/1", "artifacts/0002_tool_result.json"))
    assert bad.status_code == 200
    assert CHANGING_MESSAGE.split(":")[0] in bad.text
    # One retry on an unsealed mismatch: the torn member was fetched twice.
    assert gateway.contract_export_calls.count(
        ("abc123", "agent", "#43/1", "artifacts/0002_tool_result.json")
    ) == 2


# --- fallback: 1.0/1.1 archives keep today's parsers ------------------------


def test_fallback_timeline_keeps_the_heuristic_note():
    from agent_dashboard.contract_activity import read_archive_events

    assert read_archive_events is not None
    show, _ = _scripted_page()
    lines = (
        json.dumps(_claim(1)).encode()
        + b"\n"
        + json.dumps(
            {
                "at": "2026-11-06T08:01:12Z",
                "attempt_id": "#41/1",
                "issue": 41,
                "event": "native.tool_call",
                "level": "info",
                "text": "Bash [main] -> 0002_tool_call.json",
            }
        ).encode()
        + b"\n"
        + json.dumps(
            {
                "at": "2026-11-06T08:01:13Z",
                "attempt_id": "#41/1",
                "issue": 41,
                "event": "native.tool_result",
                "level": "info",
                "text": "Bash [main] -> 0003_tool_result.json",
            }
        ).encode()
        + b"\n"
    )
    manifest = _export_manifest([_events_entry(size=len(lines))])
    stream = _export_tar(manifest, {"events.jsonl": lines})
    client, _ = make_attempt_client(
        show=show, export=ControlExec(stdout=stream, stderr=b"", returncode=0)
    )
    body = client.get("/instances/web-1/attempt/%2341%2F1").text
    assert "paired by order" in body
    assert "open call" in body and "open result" in body
    assert '<span class="ev-thread">[main]</span>' in body


def _transcript_bytes(result_text: str) -> bytes:
    """One transcript: an empty request, a tool call, then its tool result."""
    return (
        json.dumps(
            {"kind": "request", "conversation": "step/process/1",
             "at": "2026-11-06T08:01:02Z", "new_messages": []}
        ).encode()
        + b"\n"
        + json.dumps(
            {
                "kind": "response",
                "conversation": "step/process/1",
                "at": "2026-11-06T08:01:04Z",
                "message": {
                    "type": "ai",
                    "content": [{"type": "text", "text": "Editing."}],
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "id": "t1",
                            "args": {"path": "x.py"},
                        }
                    ],
                },
            }
        ).encode()
        + b"\n"
        + json.dumps(
            {
                "kind": "request",
                "conversation": "step/process/1",
                "at": "2026-11-06T08:01:05Z",
                "new_messages": [
                    {
                        "type": "tool",
                        "content": result_text,
                        "tool_call_id": "t1",
                    }
                ],
            }
        ).encode()
        + b"\n"
    )


def _transcript_page_client(transcript: bytes):
    """Page client for a 1.0 archive carrying the given transcript member."""
    step_lines = (
        json.dumps(_claim(1)).encode()
        + b"\n"
        + json.dumps(
            _event(
                2,
                "native.step_opened",
                extra={"attempt_id": "#41/1", "text": "step opened"},
            )
        ).encode()
        + b"\n"
    )
    events_manifest = _export_manifest([_events_entry(size=len(step_lines))])
    events_stream = _export_tar(events_manifest, {"events.jsonl": step_lines})
    transcript_entry = {
        "kind": "transcript",
        "path": "transcript.jsonl",
        "size": len(transcript),
        "media_type": "application/x-ndjson",
        "sha256": hashlib.sha256(transcript).hexdigest(),
    }
    payload = {
        "contract": "1.0",
        "ok": True,
        "result": {
            "attempt": _summary(),
            "manifest": [_events_entry(size=len(step_lines)), transcript_entry],
        },
    }
    show = ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )
    transcript_manifest = _export_manifest([transcript_entry])
    transcript_stream = _export_tar(transcript_manifest, {"transcript.jsonl": transcript})
    client, gateway = make_attempt_client(
        show=show,
        export=ControlExec(stdout=events_stream, stderr=b"", returncode=0),
    )
    gateway.set_contract_attempt_export(
        "abc123",
        "#41/1",
        "transcript.jsonl",
        ControlExec(stdout=transcript_stream, stderr=b"", returncode=0),
    )
    return client


def test_transcript_fallback_verifies_the_source_first():
    client = _transcript_page_client(_transcript_bytes("edited 'x.py'"))
    body = client.get("/instances/web-1/attempt/%2341%2F1").text
    assert "paired by order" in body
    fragment = client.get(
        "/instances/web-1/attempt/%2341%2F1/transcript?file=0002_tool_call.json"
    )
    assert fragment.status_code == 200
    assert "has no independent sha256" in fragment.text
    assert "x.py" in fragment.text


def test_transcript_fragment_is_bounded_at_256kib():
    big = "y" * (ARTIFACT_PREVIEW_CAP + 100)
    client = _transcript_page_client(_transcript_bytes(big))
    fragment = client.get(
        "/instances/web-1/attempt/%2341%2F1/transcript?file=0003_tool_result.json"
    )
    assert fragment.status_code == 200
    assert "has no independent sha256" in fragment.text
    assert "truncated at 256 KiB" in fragment.text
    assert f"{len(big.encode())} B total" in fragment.text


# --- malformed metadata: quarantine versus rejection -----------------------


def test_malformed_optional_metadata_is_quarantined_with_warnings():
    payload = json.loads(_pinned_tool_calls_stdout())
    assert isinstance(payload, dict) and isinstance(payload.get("result"), dict)
    result = copy.deepcopy(payload["result"])
    for entry in result["manifest"]:
        if entry["path"] == "artifacts/0001_tool_call.json":
            entry["call_id"] = 42  # malformed: the link field is quarantined
    payload["result"] = result
    show = ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )
    lines = _contract_claim(1)
    client, _ = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    body = client.get("/instances/web-1/attempt/%2343%2F1").text
    assert "quarantined" in body
    # The call renders as its own row instead of failing the page.
    assert "open call" in body


def test_core_manifest_failure_rejects_the_manifest():
    payload = json.loads(_pinned_tool_calls_stdout())
    assert isinstance(payload, dict) and isinstance(payload.get("result"), dict)
    result = copy.deepcopy(payload["result"])
    result["manifest"] = [
        {
            "kind": "no_such_kind",
            "path": "artifacts/0001_tool_call.json",
            "size": 10,
            "media_type": "application/json",
            "sha256": "bb" * 32,
        }
    ]
    payload["result"] = result
    show = ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )
    lines = _contract_claim(1)
    client, _ = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=_events_tar(lines), stderr=b"", returncode=0),
    )
    body = client.get("/instances/web-1/attempt/%2343%2F1").text
    assert "Attempt manifest not recognised" in body


# --- complete-manifest download: raw members, verbatim ------------------------


def _raw_show_with_unknown_and_quarantined() -> tuple[list[dict], ControlExec]:
    """A sealed 1.2 show: one unknown field, one quarantined link field."""
    payload = json.loads(_pinned_tool_calls_stdout())
    manifest = payload["result"]["manifest"]
    call = next(
        entry
        for entry in manifest
        if entry["path"] == "artifacts/0001_tool_call.json"
    )
    call["future_note"] = "kept verbatim"
    result = next(
        entry
        for entry in manifest
        if entry["path"] == "artifacts/0002_tool_result.json"
    )
    result["call_id"] = 42  # malformed: quarantined, original kept for download
    return manifest, ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )


def test_manifest_download_serves_raw_members_verbatim():
    manifest, show = _raw_show_with_unknown_and_quarantined()
    client, _ = make_attempt_client("#43/1", show=show)
    response = client.get("/instances/web-1/attempt/%2343%2F1/manifest")
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-type"] == "application/json"
    doc = json.loads(response.content)
    assert doc["attempt_id"] == "#43/1"
    assert doc["sealed"] is True
    assert doc["files"] == manifest
    call = next(
        entry
        for entry in doc["files"]
        if entry["path"] == "artifacts/0001_tool_call.json"
    )
    assert call["future_note"] == "kept verbatim"
    result = next(
        entry
        for entry in doc["files"]
        if entry["path"] == "artifacts/0002_tool_result.json"
    )
    assert result["call_id"] == 42
    # The parsed model quarantines the malformed link field instead.
    parsed = parse_contract_attempts_show(show.stdout, 0, attempt_id="#43/1")
    assert parsed.ok and parsed.manifest_warnings
    parsed_result = next(
        entry
        for entry in parsed.manifest
        if entry.path == "artifacts/0002_tool_result.json"
    )
    assert parsed_result.call_id is None
    assert list(parsed.raw_manifest) == manifest


def test_manifest_download_guards_answer_before_any_show_exec():
    client, gateway = make_attempt_client()
    response = client.get("/instances/gone/attempt/%2343%2F1/manifest")
    assert response.status_code == 404
    assert "Unknown Managed instance" in response.text
    response = client.get("/instances/web-1/attempt/-x/manifest")
    assert response.status_code == 404
    assert "Invalid attempt ID" in response.text
    response = client.get("/instances/web-1/attempt/%2343%2F1/manifest")
    assert response.status_code == 404
    assert "did not list it" in response.text
    assert gateway.contract_show_calls == []


def test_transcript_fragment_unknown_instance_stays_200():
    client, gateway = make_attempt_client()
    response = client.get(
        "/instances/gone/attempt/%2343%2F1/transcript?file=0001_tool_call.json"
    )
    assert response.status_code == 200
    assert "Unknown Managed instance" in response.text
    assert gateway.contract_show_calls == []


def test_contract_timeline_shows_level_column_for_events_and_actions():
    client, _ = _pinned_page()
    body = client.get("/instances/web-1/attempt/%2343%2F1").text
    assert "<tr><th>#</th><th>Time</th><th>Level</th><th>Kind</th><th>Detail</th></tr>" in body
    # Event rows carry their level badge; action rows read INFO.
    assert '<span class="ev-level lvl-info">info</span>' in body
    assert body.count('<span class="ev-level lvl-INFO">INFO</span>') == 5


def test_timeline_pages_actions_when_events_fail():
    pair_count = 250
    payload = _big_show(pair_count, 0)
    show = ControlExec(
        stdout=json.dumps(payload).encode(), stderr=b"", returncode=0
    )
    client, _ = make_attempt_client(
        "#43/1",
        show=show,
        export=ControlExec(stdout=b"not a tar", stderr=b"", returncode=1),
    )
    first = client.get("/instances/web-1/attempt/%2343%2F1").text
    assert "Attempt export for" in first and "failed" in first
    assert f"page 1/2, {pair_count} rows, 0 events" in first
    second = client.get("/instances/web-1/attempt/%2343%2F1?page=2").text
    assert f"page 2/2, {pair_count} rows, 0 events" in second


def test_manifest_action_detection_covers_every_link_field():
    base = {
        "kind": "tool_call",
        "path": "a.json",
        "size": 1,
        "media_type": "application/json",
        "sha256": "ab" * 32,
        "size_text": "1 B",
    }
    assert LINK_FIELD_NAMES == ("at", "call_id", "tool", "origin", "conversation")
    assert manifest_has_action_fields(()) is False
    assert manifest_has_action_fields((ContractManifestEntry(**base),)) is False
    for field in LINK_FIELD_NAMES:
        entry = ContractManifestEntry(**{**base, field: "x"})
        assert manifest_has_action_fields((entry,)) is True


def _id_action(key, *, call_tool="", result_tool="", call_ts="", result_ts=""):
    return TimelineAction(
        key=key,
        call=ActionMember(
            path="c.json",
            kind="tool_call",
            role="call",
            tool=call_tool,
            timestamp_text=call_ts,
        )
        if call_tool or call_ts
        else None,
        result=ActionMember(
            path="r.json",
            kind="tool_result",
            role="result",
            tool=result_tool,
            timestamp_text=result_ts,
        )
        if result_tool or result_ts
        else None,
        paired_exact=True,
    )


def test_action_builders_number_rows_in_order():
    show = parse_contract_attempts_show(
        _pinned_tool_calls_stdout(), 0, attempt_id="#43/1"
    )
    actions, _referenced = build_id_actions(show.manifest)
    # Two exact pairs, two model outputs, one lone call, manifest order kept.
    assert [action.key for action in actions] == ["a0", "a1", "a2", "a3", "a4"]
    assert [action.timestamp_text for action in actions] == sorted(
        action.timestamp_text for action in actions
    )
    lines = (
        b'{"at": "2026-11-21T09:00:00Z", "level": "info", '
        b'"event": "native.tool_call", "text": "Bash [main] -> 0001_tool_call.json"}\n'
        b'{"at": "2026-11-21T09:00:09Z", "level": "info", '
        b'"event": "native.tool_result", "text": "Bash [main] -> 0002_tool_result.json"}\n'
    )
    rows = read_archive_events(lines)
    heuristic, _ = build_heuristic_actions(rows, None, source="transcript")
    assert [action.key for action in heuristic] == ["a0"]
    assert heuristic[0].heuristic is True


def test_action_member_text_prefers_call_over_result():
    action = _id_action("a0", call_tool="Grep", result_tool="Bash")
    assert action.tool_text == "Grep"
    lone = _id_action("a1", result_tool="Bash")
    assert lone.tool_text == "Bash"
    assert TimelineAction(key="a2").tool_text == ""
    assert TimelineAction(key="a3").conversation_text == ""
    assert TimelineAction(key="a4").origin_text == ""


def test_action_matches_searches_every_member_field():
    action = TimelineAction(
        key="a0",
        call=ActionMember(
            path="artifacts/0001_tool_call.json",
            kind="tool_call",
            role="call",
            tool="Read",
            conversation="Main",
            origin="subagent-1",
        ),
    )
    assert action.matches("read")
    assert action.matches("MAIN")
    assert action.matches("SubAgent")
    assert action.matches("tool_call")
    assert action.matches("0001_tool_call")
    assert not action.matches("bash")
    assert TimelineAction(key="a1").matches("anything") is False


# --- dependency: the contract library stays on the 1.2 pin -------------------


def test_contract_library_pin_is_v1_2_0():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    assert "agent-operator-contract.git@v1.2.0" in (root / "pyproject.toml").read_text()
    assert "?rev=v1.2.0" in (root / "uv.lock").read_text()
