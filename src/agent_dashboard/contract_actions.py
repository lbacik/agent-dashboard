"""Contract Attempt actions: one timeline row per tool call or model output.

Since contract 1.2 an archive manifest entry may carry the action link
fields (``at``, ``call_id``, ``tool``, ``origin``, ``conversation``). One
action groups the ``tool_call`` and ``tool_result`` entries sharing one
equal, nonempty ``call_id``; each ``model_output`` entry is its own action.
Pairing is exact: a missing, unmatched or ambiguous (duplicated) ID stays
separate and never silently pairs, and no heuristic ever fills a gap in an
ID-based action.

Without link fields (1.0/1.1 archives) actions come from the archive event
rows naming Evidence files (or the transcript's synthetic rows when the
events name none), paired with today's heuristic FIFO pairing and labelled
``paired by order``.

The timeline merges Contract Events with these actions: dated rows order
chronologically (valid timestamps normalized to UTC, events before actions
at a tie, then event line number / manifest index within each source), and
rows with missing or invalid timestamps sort after dated rows in source
order without implying chronology. An action takes its call timestamp, or
its result timestamp when there is no call; fallback actions use their
source event or transcript timestamp.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from .activity import parse_ts
from .attempt_log import LogEvent, pair_tool_calls
from .contract_attempt import LINK_FIELD_NAMES, ContractManifestEntry

#: Manifest kinds that describe actions (tool calls, results, model outputs).
ACTION_KINDS = ("tool_call", "tool_result", "model_output")

#: Actions per page on the contract Attempt timeline, like the legacy page.
TIMELINE_PAGE_SIZE = 200

#: One merged timeline row is either a Contract Event or an action.
RowKind = Literal["event", "action"]

#: One action member slot: the call, its result, or a model output.
MemberRole = Literal["call", "result", "output"]

#: Where an action member came from: the show manifest, or the transcript
#: fallback's synthetic in-memory files.
MemberSource = Literal["manifest", "transcript"]


def manifest_has_action_fields(entries: Sequence[Any]) -> bool:
    """Whether any action-kind entry carries 1.2 link fields.

    Only ``tool_call``, ``tool_result`` and ``model_output`` entries count:
    link-shaped data anywhere else never switches the timeline or the
    Activity widget into action mode. The field names come from the single
    canonical tuple in :mod:`contract_attempt`. Never raises.
    """
    try:
        rows = tuple(entries)
    except TypeError:
        return False
    for entry in rows:
        if not isinstance(entry, ContractManifestEntry):
            continue
        if entry.kind not in ACTION_KINDS:
            continue
        if any(getattr(entry, field, None) is not None for field in LINK_FIELD_NAMES):
            return True
    return False


@dataclass(frozen=True)
class ActionMember:
    """One artifact slot of an action: a call, a result or a model output."""

    path: str
    kind: str
    role: MemberRole
    tool: str = ""
    thread: str | None = None
    conversation: str = ""
    origin: str = ""
    timestamp_text: str = ""
    source: MemberSource = "manifest"
    entry: ContractManifestEntry | None = None


@dataclass(frozen=True)
class TimelineAction:
    """One timeline action row: a paired call, a lone side, or one output."""

    key: str
    call: ActionMember | None = None
    result: ActionMember | None = None
    output: ActionMember | None = None
    paired_exact: bool = False
    heuristic: bool = False
    timestamp_text: str = ""
    order: int = 0

    def _member_text(self, field: str) -> str:
        """The first value any member names for one text field (call first)."""
        for member in (self.call, self.result, self.output):
            if member is None:
                continue
            try:
                value = getattr(member, field)
            except AttributeError:
                continue
            if value:
                return value
        return ""

    @property
    def tool_text(self) -> str:
        """The tool name when any member names one."""
        return self._member_text("tool")

    @property
    def conversation_text(self) -> str:
        """The conversation label when any member names one."""
        return self._member_text("conversation")

    @property
    def origin_text(self) -> str:
        """The origin label when any member names one."""
        return self._member_text("origin")

    @property
    def kind_text(self) -> str:
        """The artifact kinds this action groups, e.g. ``tool_call + tool_result``."""
        kinds = [
            member.kind
            for member in (self.call, self.result, self.output)
            if member is not None
        ]
        return " + ".join(kinds)

    def matches(self, needle: str) -> bool:
        """Whether one action matches the ``q`` filter text.

        The match is case-insensitive over the action's tool, conversation,
        origin and kind texts plus every member's path, tool, conversation
        and origin. Never raises.
        """
        try:
            haystacks = [
                self.tool_text,
                self.conversation_text,
                self.origin_text,
                self.kind_text,
            ]
            for member in (self.call, self.result, self.output):
                if member is not None:
                    haystacks.append(member.path)
                    haystacks.append(member.tool)
                    haystacks.append(member.conversation)
                    haystacks.append(member.origin)
            blob = "\n".join(part for part in haystacks if part).lower()
            return needle.lower() in blob
        except Exception:
            return False


def _rekey(actions: list[TimelineAction]) -> tuple[TimelineAction, ...]:
    """Number manifest-order actions ``a0``, ``a1``, … preserving order."""
    return tuple(
        TimelineAction(
            key=f"a{position}",
            call=action.call,
            result=action.result,
            output=action.output,
            paired_exact=action.paired_exact,
            heuristic=action.heuristic,
            timestamp_text=action.timestamp_text,
            order=action.order,
        )
        for position, action in enumerate(actions)
    )


def _member_from_entry(
    entry: ContractManifestEntry, role: MemberRole
) -> ActionMember:
    """One manifest-backed action member."""
    return ActionMember(
        path=entry.path,
        kind=entry.kind,
        role=role,
        tool=entry.tool or "",
        conversation=entry.conversation or "",
        origin=entry.origin or "",
        timestamp_text=entry.at or "",
        source="manifest",
        entry=entry,
    )


def build_id_actions(
    entries: Sequence[ContractManifestEntry],
) -> tuple[tuple[TimelineAction, ...], frozenset[str]]:
    """Group 1.2 manifest entries into exact actions.

    One ``tool_call`` plus one ``tool_result`` sharing one equal, nonempty
    ``call_id`` become one paired action; every ``model_output`` entry is its
    own action. A missing, unmatched or ambiguous (duplicated) ID stays
    separate: each such entry renders its own row with its available slot and
    metadata. Returns the actions in manifest order plus every referenced
    artifact path. Never raises.
    """
    try:
        ordered = sorted(
            (entry for entry in entries if isinstance(entry, ContractManifestEntry)),
            key=lambda entry: entry.index,
        )
    except Exception:
        return (), frozenset()
    calls: dict[str, list[ContractManifestEntry]] = {}
    results: dict[str, list[ContractManifestEntry]] = {}
    for entry in ordered:
        if entry.kind == "tool_call" and entry.call_id:
            calls.setdefault(entry.call_id, []).append(entry)
        elif entry.kind == "tool_result" and entry.call_id:
            results.setdefault(entry.call_id, []).append(entry)
    paired_ids = {
        call_id
        for call_id in calls
        if len(calls[call_id]) == 1 and len(results.get(call_id, ())) == 1
    }
    emitted: set[int] = set()
    actions: list[TimelineAction] = []
    referenced: set[str] = set()

    def _emit(action: TimelineAction, members: Sequence[ContractManifestEntry]) -> None:
        actions.append(action)
        for member in members:
            emitted.add(id(member))
            referenced.add(member.path)

    for entry in ordered:
        if id(entry) in emitted:
            continue
        if (
            entry.kind == "tool_call"
            and entry.call_id
            and entry.call_id in paired_ids
        ):
            call = entry
            result = results[entry.call_id][0]
            _emit(
                TimelineAction(
                    key="",
                    call=_member_from_entry(call, "call"),
                    result=_member_from_entry(result, "result"),
                    paired_exact=True,
                    timestamp_text=call.at or result.at or "",
                    order=call.index,
                ),
                (call, result),
            )
        elif entry.kind == "tool_call":
            _emit(
                TimelineAction(
                    key="",
                    call=_member_from_entry(entry, "call"),
                    timestamp_text=entry.at or "",
                    order=entry.index,
                ),
                (entry,),
            )
        elif entry.kind == "tool_result":
            if entry.call_id and entry.call_id in paired_ids:
                continue  # emitted with its call above
            _emit(
                TimelineAction(
                    key="",
                    result=_member_from_entry(entry, "result"),
                    timestamp_text=entry.at or "",
                    order=entry.index,
                ),
                (entry,),
            )
        elif entry.kind == "model_output":
            _emit(
                TimelineAction(
                    key="",
                    output=_member_from_entry(entry, "output"),
                    timestamp_text=entry.at or "",
                    order=entry.index,
                ),
                (entry,),
            )
    return _rekey(actions), frozenset(referenced)


def _member_from_row(
    row: LogEvent,
    role: MemberRole,
    manifest_by_path: dict[str, ContractManifestEntry],
    *,
    source: MemberSource,
) -> ActionMember:
    """One fallback action member from an event row naming a file."""
    evidence = row.evidence
    assert evidence is not None
    entry = manifest_by_path.get(evidence.file)
    kind = (
        entry.kind
        if entry is not None
        else {
            "tool_call": "tool_call",
            "tool_result": "tool_result",
            "model_response": "model_output",
        }.get(row.event, "other")
    )
    return ActionMember(
        path=evidence.file,
        kind=kind,
        role=role,
        tool=evidence.tool or "",
        thread=evidence.thread,
        conversation=evidence.thread or "",
        timestamp_text=row.timestamp_text,
        source=source,
        entry=entry,
    )


def build_heuristic_actions(
    rows: Sequence[LogEvent],
    manifest_by_path: dict[str, ContractManifestEntry] | None = None,
    *,
    source: MemberSource = "manifest",
) -> tuple[tuple[TimelineAction, ...], frozenset[str]]:
    """Group 1.0/1.1 evidence rows into heuristic actions.

    Calls pair with results FIFO per ``(tool, thread)`` (today's pairing);
    every model response naming a file is its own output action. Unpaired
    sides stay separate. Every pair carries ``heuristic`` so the timeline
    labels it ``paired by order``. Returns the actions in row order plus
    every referenced artifact path. Never raises.
    """
    try:
        ordered = tuple(row for row in rows if isinstance(row, LogEvent))
    except TypeError:
        return (), frozenset()
    lookup = dict(manifest_by_path) if manifest_by_path else {}
    try:
        pairs = pair_tool_calls(ordered)
    except Exception:
        pairs = {}
    by_seq = {row.seq: row for row in ordered}
    used: set[int] = set()
    actions: list[TimelineAction] = []
    referenced: set[str] = set()

    def _emit(action: TimelineAction, paths: Sequence[str]) -> None:
        actions.append(action)
        referenced.update(paths)

    for row in ordered:
        if row.evidence is None or row.seq in used:
            continue
        if row.event == "tool_call":
            mate = pairs.get(row.seq)
            mate_row = by_seq.get(mate) if mate is not None else None
            if (
                mate_row is not None
                and mate_row.event == "tool_result"
                and mate_row.evidence is not None
            ):
                used.add(row.seq)
                used.add(mate_row.seq)
                _emit(
                    TimelineAction(
                        key="",
                        call=_member_from_row(row, "call", lookup, source=source),
                        result=_member_from_row(
                            mate_row, "result", lookup, source=source
                        ),
                        heuristic=True,
                        timestamp_text=row.timestamp_text
                        or mate_row.timestamp_text,
                        order=row.seq,
                    ),
                    (row.evidence.file, mate_row.evidence.file),
                )
            else:
                used.add(row.seq)
                _emit(
                    TimelineAction(
                        key="",
                        call=_member_from_row(row, "call", lookup, source=source),
                        heuristic=False,
                        timestamp_text=row.timestamp_text,
                        order=row.seq,
                    ),
                    (row.evidence.file,),
                )
        elif row.event == "tool_result":
            used.add(row.seq)
            _emit(
                TimelineAction(
                    key="",
                    result=_member_from_row(row, "result", lookup, source=source),
                    heuristic=False,
                    timestamp_text=row.timestamp_text,
                    order=row.seq,
                ),
                (row.evidence.file,),
            )
        elif row.event == "model_response":
            used.add(row.seq)
            _emit(
                TimelineAction(
                    key="",
                    output=_member_from_row(row, "output", lookup, source=source),
                    heuristic=False,
                    timestamp_text=row.timestamp_text,
                    order=row.seq,
                ),
                (row.evidence.file,),
            )
    return _rekey(actions), frozenset(referenced)


@dataclass(frozen=True)
class TimelineRow:
    """One merged timeline row: a Contract Event or an action."""

    kind: RowKind
    seq: int = 0  # event line number, or action order for undated ties
    event: Any = None
    action: TimelineAction | None = None


def _sort_time(text: str) -> datetime | None:
    """Parse a row timestamp, normalizing valid values to UTC."""
    try:
        parsed = parse_ts(text)
    except Exception:
        return None
    return parsed


def merge_timeline(
    events: Sequence[Any], actions: Sequence[TimelineAction]
) -> tuple[TimelineRow, ...]:
    """Merge Contract Events with actions into one timeline.

    Dated rows order chronologically; events sort before actions at a tie,
    then by event line number / manifest index within each source. Rows with
    missing or invalid timestamps sort after dated rows in source order
    without implying chronology. Contract Events are preserved even when an
    action describes the same activity. Never raises.
    """
    try:
        event_rows = tuple(events)
    except TypeError:
        event_rows = ()
    try:
        action_rows = tuple(actions)
    except TypeError:
        action_rows = ()
    dated: list[tuple[Any, TimelineRow]] = []
    undated: list[tuple[int, int, TimelineRow]] = []
    for event in event_rows:
        timestamp = getattr(event, "timestamp_text", "")
        moment = _sort_time(timestamp) if isinstance(timestamp, str) else None
        row = TimelineRow(kind="event", seq=getattr(event, "seq", 0), event=event)
        if moment is None:
            undated.append((0, getattr(event, "seq", 0), row))
        else:
            dated.append(((moment, 0, getattr(event, "seq", 0)), row))
    for action in action_rows:
        if not isinstance(action, TimelineAction):
            continue
        moment = _sort_time(action.timestamp_text)
        row = TimelineRow(kind="action", seq=action.order, action=action)
        if moment is None:
            undated.append((1, action.order, row))
        else:
            dated.append(((moment, 1, action.order), row))
    dated.sort(key=lambda item: item[0])
    undated.sort(key=lambda item: (item[0], item[1]))
    return tuple(row for _, row in dated) + tuple(row for _, _, row in undated)
