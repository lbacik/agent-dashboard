"""Contract Activity: ``Now`` and ``Last call`` from the Attempt Archive.

The drawer's Activity widget shows the same panes for a contract instance
as for a legacy one (ADR 0017): the tool call running now (or the agent's
step outside the model, or the model working), and the last paired call
with its response. The legacy widget
reads the Attempt log tail; a contract instance exposes the same material
through its Attempt Archive instead:

- ``events.jsonl`` (the contract requires it in every archive) holds the
  attempt's events. A backend that reports its tool calls as
  ``native.tool_call``/``native.tool_result``/``native.model_response``
  events whose text names the Evidence file (``Bash [main] ->
  0244_tool_call.json``, simple-coding-agent's shape) maps one-to-one onto
  the legacy event rows, so :func:`activity.find_activity` and the legacy
  previews apply unchanged.
- the Evidence files themselves are archive members (``tool_call``,
  ``tool_result``, ``model_output`` kinds), read in one
  ``attempts export --path ...`` exec.
- a backend whose ``events.jsonl`` names no Evidence (coding-agent's
  carries only lifecycle and step events) keeps its model turns in a
  ``transcript.jsonl`` member instead: one ``request``/``response`` record
  per model call, tool calls and results inline. :func:`read_transcript`
  maps it onto the same legacy rows plus in-memory Evidence files, so the
  same panes render. A backend with neither shows its latest event as the
  agent's step, never as an error.

Every member is verified (size and ``sha256``) against the export's own
manifest before it is used. The live widget keeps only the last verified
rendered Activity between reads (issue #231; the Sealed-only rule for raw
archives in ADR 0014 stays intact): a torn read is discarded and never
replaces the last good result, and is not retried within the cycle.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .activity import Activity, parse_ts
from .attempt_log import EvidenceRef, LogEvent, read_log_event
from .contract_actions import TimelineAction
from .contract_attempt import extract_export_member, parse_contract_attempt_export

#: The archive member holding the attempt's events (contract-required name).
EVENTS_PATH = "events.jsonl"

#: Native event names that map onto the legacy Evidence events.
NATIVE_EVIDENCE_EVENTS = {
    "native.tool_call": "tool_call",
    "native.tool_result": "tool_result",
    "native.model_response": "model_response",
}


def read_archive_events(data: bytes) -> tuple[LogEvent, ...]:
    """Read ``events.jsonl`` bytes into ordered legacy event rows.

    Each Contract Event becomes one row: ``at`` is the timestamp, ``text``
    the detail, and the native Evidence events take their legacy names so
    the Evidence reference parses. ``seq`` is the 1-based line number.
    Undecodable lines become synthetic rows; never raises.
    """
    if not isinstance(data, bytes):
        return ()
    rows: list[LogEvent] = []
    for seq, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry: Any = json.loads(line)
        except ValueError:
            entry = line
        if isinstance(entry, dict):
            name = entry.get("event")
            level = entry.get("level")
            entry = {
                "timestamp": entry.get("at"),
                "level": level.upper() if isinstance(level, str) else level,
                "event": NATIVE_EVIDENCE_EVENTS.get(name, name)
                if isinstance(name, str)
                else name,
                "detail": entry.get("text"),
            }
        rows.append(read_log_event(entry, seq))
    return tuple(rows)


#: The archive member holding the model transcript (coding-agent's name).
TRANSCRIPT_PATH = "transcript.jsonl"


def has_evidence(rows: Sequence[LogEvent]) -> bool:
    """Whether any row names an Evidence file (the events carry tool calls)."""
    return any(row.evidence is not None for row in rows)


@dataclass(frozen=True)
class TranscriptActivity:
    """A transcript as legacy event rows plus the Evidence files they name."""

    events: tuple[LogEvent, ...] = ()
    files: dict[str, bytes] | None = None


def _thread(conversation: Any) -> str:
    """The legacy thread tag for a transcript conversation label."""
    if (
        isinstance(conversation, str)
        and conversation.startswith("subagent:")
        and "]" not in conversation
        and len(conversation) > len("subagent:")
    ):
        return conversation
    return "main"


def _message_text(content: Any) -> str:
    """The model's text from a response's content (thinking when no text)."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    thinking: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
            thinking.append(block["thinking"])
    return "\n".join(texts or thinking).strip()


def _tool_output(content: Any) -> str:
    """A tool message's content as text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text") if isinstance(block, dict) else block
            for block in content
        ]
        if all(isinstance(part, str) for part in parts):
            return "\n".join(parts)
    return json.dumps(content, indent=1, ensure_ascii=False, default=str)


def read_transcript(data: bytes) -> TranscriptActivity:
    """Map ``transcript.jsonl`` bytes onto legacy rows and Evidence files.

    Every ``response`` record becomes a ``model_response`` row (linking its
    text, when it has any) followed by one ``tool_call`` row per call;
    every ``request`` record becomes a plain ``model_request`` row (so the
    model-working time runs from the request) after one ``tool_result`` row
    per tool message it carries, matched to its call by id. The Evidence
    files are synthesized in memory under numbered names, so
    :func:`activity.find_activity` and the previews apply unchanged. A
    conversation's last call (an accepted exit) has no result in the
    transcript. Undecodable lines are skipped; never raises.
    """
    if not isinstance(data, bytes):
        return TranscriptActivity()
    rows: list[LogEvent] = []
    files: dict[str, bytes] = {}
    calls: dict[str, tuple[str, str]] = {}  # call id -> (tool, thread)

    def add(at: Any, event: str, detail: str) -> None:
        rows.append(
            read_log_event(
                {"timestamp": at, "level": "INFO", "event": event, "detail": detail},
                len(rows) + 1,
            )
        )

    def evidence(suffix: str, content: bytes) -> str:
        name = f"{len(files) + 1:04d}_{suffix}"
        files[name] = content
        return name

    for line in data.decode("utf-8", errors="replace").splitlines():
        try:
            record: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        at = record.get("at")
        thread = _thread(record.get("conversation"))
        if record.get("kind") == "response":
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            text = _message_text(message.get("content"))
            if text:
                file = evidence("model_response.txt", text.encode("utf-8"))
                add(at, "model_response", f"-> {file} (chars={len(text)})")
            else:
                add(at, "model_response", "")
            tool_calls = message.get("tool_calls")
            for call in tool_calls if isinstance(tool_calls, list) else ():
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    continue
                tool = call["name"]
                args = call.get("args")
                file = evidence(
                    "tool_call.json",
                    json.dumps(
                        args if isinstance(args, dict) else {"args": args},
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8"),
                )
                if isinstance(call.get("id"), str):
                    calls[call["id"]] = (tool, thread)
                add(at, "tool_call", f"{tool} [{thread}] -> {file}")
        elif record.get("kind") == "request":
            new_messages = record.get("new_messages")
            for message in new_messages if isinstance(new_messages, list) else ():
                if not isinstance(message, dict) or message.get("type") != "tool":
                    continue
                call = calls.pop(str(message.get("tool_call_id")), None)
                if call is None:
                    continue
                tool, call_thread = call
                output = _tool_output(message.get("content"))
                file = evidence("tool_result.json", output.encode("utf-8"))
                add(at, "tool_result", f"{tool} [{call_thread}] -> {file}")
            add(at, "model_request", "")
    return TranscriptActivity(tuple(rows), files)


#: Bound for one action-mode store, so a long-lived dashboard never grows
#: it without limit (mirrors the activity-view cache bound).
ACTION_MODE_LIMIT = 256


class ActionModeCache:
    """Remembered per-attempt action mode, scoped to one dashboard app.

    True reads Now / Last call from the 1.2 manifest action fields, False
    keeps the 1.0/1.1 event parsers. Bounded with oldest-first eviction, like
    the other app-scoped caches. Never raises.
    """

    def __init__(self, limit: int = ACTION_MODE_LIMIT) -> None:
        self._modes: dict[tuple[str, str], bool] = {}
        try:
            self._limit = max(1, int(limit))
        except (TypeError, ValueError):
            self._limit = ACTION_MODE_LIMIT

    def known(self, instance: str, attempt_id: str) -> bool | None:
        """The remembered action mode for one attempt, or None when unseen."""
        try:
            return self._modes.get((instance, attempt_id))
        except TypeError:
            return None

    def remember(self, instance: str, attempt_id: str, action: bool) -> None:
        """Remember one attempt's action mode, evicting the oldest first."""
        try:
            key = (instance, attempt_id)
        except TypeError:
            return
        if key not in self._modes and len(self._modes) >= self._limit:
            self._modes.pop(next(iter(self._modes)))
        self._modes[key] = bool(action)


def _manifest_event(
    seq: int, event: str, member: Any, timestamp_text: str
) -> LogEvent:
    """One synthetic legacy row for a 1.2 action member.

    The tool and conversation/origin travel in the Evidence reference (the
    file is the manifest path), so the shared panes and previews render
    unchanged. Never raises.
    """
    try:
        tool = member.tool if isinstance(member.tool, str) else ""
        conversation = (
            member.conversation if isinstance(member.conversation, str) else ""
        )
        path = member.path if isinstance(member.path, str) else ""
    except AttributeError:
        tool, conversation, path = "", "", ""
    thread = "main" if conversation in ("", "main") else f"subagent:{conversation}"
    try:
        stamp = parse_ts(timestamp_text)
        time_text = timestamp_text[11:19] if len(timestamp_text) >= 19 else ""
    except Exception:
        stamp, time_text = None, ""
    return LogEvent(
        seq=seq,
        timestamp_text=timestamp_text if stamp is not None else "",
        time_text=time_text if stamp is not None else "",
        level="INFO",
        level_known=True,
        event=event,
        detail=f"{tool} [{thread}] -> {path}".strip(),
        evidence=EvidenceRef(tool=tool, thread=thread, file=path),
    )


def _action_order(action: TimelineAction) -> tuple[int, Any, int]:
    """Selection order: dated actions by time, undated after in source order.

    Undated actions sort last for display and are not thereby newest: they
    only decide Now / Last call when nothing is dated.
    """
    try:
        moment = parse_ts(action.timestamp_text)
    except Exception:
        moment = None
    if moment is None:
        return (0, 0, action.order)
    try:
        stamp = moment.timestamp()
    except Exception:
        return (0, 0, action.order)
    return (1, stamp, action.order)


def _lone_call_is_ambiguous(actions: Sequence[TimelineAction], member: Any) -> bool:
    """Whether a lone call's ID is shared, so it must never read as running.

    An unambiguous unmatched call may show as awaiting its result, but a
    duplicated ``call_id`` (more than one call entry, or a result entry that
    never paired) is never a running call. Members without a manifest entry
    or ID carry no pairing signal and read as unambiguous; an entry whose
    duplicated ``call_id`` was quarantined while parsing the manifest stays
    ambiguous although it no longer carries the ID. Never raises.
    """
    try:
        entry = member.entry
        if entry is not None and entry.call_id_ambiguous is True:
            return True
        call_id = entry.call_id if entry is not None else ""
    except Exception:
        return False
    if not isinstance(call_id, str) or not call_id:
        return False
    calls = 0
    results = 0
    try:
        for action in actions:
            if not isinstance(action, TimelineAction):
                continue
            for role_member in (action.call, action.result):
                try:
                    other = role_member.entry if role_member is not None else None
                    other_id = other.call_id if other is not None else ""
                except Exception:
                    continue
                if other_id == call_id:
                    if role_member is action.call:
                        calls += 1
                    else:
                        results += 1
    except Exception:
        return False
    return not (calls == 1 and results == 0)


def find_manifest_activity(actions: Sequence[TimelineAction]) -> Activity:
    """Derive the widget state from 1.2 manifest actions, exactly paired.

    The latest dated action (source-order tie-break) decides Now: an
    unambiguous unmatched call reads as awaiting result, a paired call or a
    model output means no active call was observed. An unmatched result is
    never a running call. Last call is the latest dated complete uniquely
    paired call by call time; with no dated pair the latest complete pair in
    source order wins with ``time_unknown`` set. No actions means no activity
    observed. Never raises.
    """
    try:
        ordered = tuple(
            action for action in actions if isinstance(action, TimelineAction)
        )
    except TypeError:
        return Activity("empty")
    if not ordered:
        return Activity("empty")
    try:
        latest = max(ordered, key=_action_order)
    except Exception:
        return Activity("empty")
    seq = 0

    def _row(event: str, member: Any, timestamp_text: str) -> LogEvent:
        nonlocal seq
        seq += 1
        return _manifest_event(seq, event, member, timestamp_text)

    if (
        latest.call is not None
        and latest.result is None
        and not _lone_call_is_ambiguous(ordered, latest.call)
    ):
        current = (_row("tool_call", latest.call, latest.call.timestamp_text),)
        since: LogEvent | None = current[0]
        state = "tool"
    elif latest.result is not None and latest.call is None:
        current = ()
        since = _row("tool_result", latest.result, latest.result.timestamp_text)
        state = "model"
    else:
        current = ()
        anchor = latest.output or latest.call or latest.result
        since = (
            _row(
                "model_response" if latest.output is not None else "tool_call",
                anchor,
                latest.timestamp_text,
            )
            if anchor is not None
            else None
        )
        state = "model"
    complete = [
        action
        for action in ordered
        if action.paired_exact
        and action.call is not None
        and action.result is not None
    ]
    last_call_event: LogEvent | None = None
    last_result_event: LogEvent | None = None
    time_unknown = False
    if complete:
        try:
            dated = [
                action
                for action in complete
                if parse_ts(action.call.timestamp_text) is not None  # type: ignore[union-attr]
            ]
        except Exception:
            dated = []
        if dated:
            try:
                pick = max(
                    dated,
                    key=lambda action: (
                        parse_ts(action.call.timestamp_text).timestamp(),  # type: ignore[union-attr]
                        action.order,
                    ),
                )
            except Exception:
                pick = None
        else:
            try:
                pick = max(complete, key=lambda action: action.order)
            except Exception:
                pick = None
            time_unknown = pick is not None
        if pick is not None:
            last_call_event = _row("tool_call", pick.call, pick.call.timestamp_text)  # type: ignore[union-attr]
            last_result_event = _row(  # type: ignore[union-attr]
                "tool_result", pick.result, pick.result.timestamp_text
            )
    outputs = [action for action in ordered if action.output is not None]
    message_event: LogEvent | None = None
    if outputs:
        try:
            newest = max(outputs, key=_action_order)
        except Exception:
            newest = None
        if newest is not None and newest.output is not None:
            message_event = _row(
                "model_response", newest.output, newest.output.timestamp_text
            )
    return Activity(state, current, since, last_call_event, last_result_event,
                    message_event, time_unknown)


@dataclass(frozen=True)
class MembersResult:
    """One verified multi-member export: the members' bytes, or why not."""

    ok: bool
    error: str | None = None
    members: dict[str, bytes] | None = None


def _verify(data: bytes, manifest: dict[str, Any], path: str) -> str | None:
    """Check one member against its export-manifest entry; ``None`` when good."""
    files = manifest.get("files") if isinstance(manifest, dict) else None
    entry = next(
        (
            item
            for item in files or ()
            if isinstance(item, dict) and item.get("path") == path
        ),
        None,
    )
    if entry is None:
        return f"export file {path!r} is not in the archive manifest"
    if entry.get("size") != len(data):
        return f"export file {path!r} does not match its manifest size"
    if entry.get("sha256") != hashlib.sha256(data).hexdigest():
        return f"export file {path!r} does not match its manifest sha256"
    return None


def parse_export_members(
    stdout: bytes, returncode: int | None, paths: Sequence[str], *, attempt_id: str = "?"
) -> MembersResult:
    """Parse one ``attempts export --path ...`` exec into verified members.

    A failed exec reads like a single-member export (the same messages); a
    member missing from the stream or failing its manifest size or
    ``sha256`` (a torn read of a moving archive) fails the whole read.
    Never raises.
    """
    wanted = list(paths)
    if not wanted:
        return MembersResult(ok=False, error="no archive member requested")
    if returncode != 0 or isinstance(returncode, bool):
        failed = parse_contract_attempt_export(
            stdout, returncode, attempt_id=attempt_id, wanted=wanted[0]
        )
        return MembersResult(ok=False, error=failed.error)
    members: dict[str, bytes] = {}
    for path in wanted:
        try:
            data, manifest = extract_export_member(stdout, path)
        except ValueError as exc:
            return MembersResult(ok=False, error=f"Could not read the archive: {exc}")
        problem = _verify(data, manifest, path)
        if problem is not None:
            return MembersResult(ok=False, error=f"Could not read the archive: {problem}")
        members[path] = data
    return MembersResult(ok=True, members=members)


async def fetch_members(
    fetch: Any, paths: Sequence[str], *, attempt_id: str = "?"
) -> MembersResult:
    """Run ``fetch`` (one export exec) and verify; no retry in the live widget.

    The archive of a running attempt moves (``events.jsonl`` grows), so a
    read whose member disagrees with its manifest reads as an error and the
    widget keeps the last good result until the next cycle catches up
    (issue #231). A torn read is discarded, never retried here and never
    cached. Gateway failures propagate to the caller.
    """
    first = await fetch()
    return parse_export_members(
        first.stdout, first.returncode, paths, attempt_id=attempt_id
    )
