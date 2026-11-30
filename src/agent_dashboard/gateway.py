"""Docker gateway: the only module that builds Docker argv.

All Docker access uses argv lists (no shell). The gateway exposes discovery
(``list_instances``), one telemetry exec per running container
(``telemetry``), one Attempt log history exec per running container
(``attempt_history``), the per-attempt event stream reads, and one Evidence
file read per file (``read_file``), and one Control action or command-status
exec per live instance (``control`` / ``command_status``, at most one in
flight per container). Stopped containers cannot run ``docker
exec``, so their Attempt logs arrive through ``docker cp`` tree copies
(``copy_logs`` for the whole list, ``copy_run`` for one attempt), parsed on
the dashboard side with the same validation and caps. Exit codes are never
raised as errors here, except a missing Evidence file (``docker cp`` exit 1
with ``Could not find the file`` on stderr) or a missing copied tree (``no
such`` path on stderr), which map to ``FileNotFoundError``: the collector
classifies each telemetry exec into a poll outcome, and the history reader
maps its exec output into attempt summaries.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import secrets
import tarfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from agent_operator_contract import CONTRACT_MAJOR
from agent_operator_contract import client as contract_client

AGENT_ROLE_LABEL = "io.github.lbacik.simple-coding-agent.role=agent"
ONEOFF_LABEL = "com.docker.compose.oneoff"

#: Discovery labels for the contract path (ADR 0014): a container carrying
#: the contract label takes the contract path; the instance label addresses
#: it in URLs, the exec-user label selects the ``docker exec --user`` it
#: polls as, and the backend label names its engine in the Fleet view.
CONTRACT_LABEL = "io.github.lbacik.agent-operator.contract"
INSTANCE_LABEL = "io.github.lbacik.agent-operator.instance"
EXEC_USER_LABEL = "io.github.lbacik.agent-operator.exec-user"
BACKEND_LABEL = "io.github.lbacik.agent-operator.backend"

#: Marker label for the dashboard's own Offline Read helper containers (ADR
#: 0014): a network-less, read-only ``docker run --rm`` helper must never be
#: mistaken for a managed instance, so discovery ignores any container
#: carrying this label.
OFFLINE_READ_MARKER_LABEL = "io.github.lbacik.agent-dashboard.offline-read"

#: Container paths through discovery: the legacy telemetry path or the
#: contract ``agentctl --contract 1 status`` path (ADR 0014).
LEGACY_PATH = "legacy"
CONTRACT_PATH = "contract"

# Tab-separated columns: id, name, state, oneoff label value, then the
# contract discovery labels (contract presence, instance, exec user,
# backend) plus the Offline Read marker. A row whose contract column is
# non-empty takes the contract path; otherwise it is a legacy instance.
PS_FORMAT = (
    '{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Label "com.docker.compose.oneoff"}}'
    f'\t{{{{.Label "{CONTRACT_LABEL}"}}}}'
    f'\t{{{{.Label "{INSTANCE_LABEL}"}}}}'
    f'\t{{{{.Label "{EXEC_USER_LABEL}"}}}}'
    f'\t{{{{.Label "{BACKEND_LABEL}"}}}}'
    f'\t{{{{.Label "{OFFLINE_READ_MARKER_LABEL}"}}}}'
)

AGENT_USER = "agent"
AGENTCTL_PATH = "/usr/local/bin/agentctl"

#: Docker container IDs are hex (short or full length); the gateway addresses
#: containers by ID only, never by name, so anything else is rejected before
#: an argv is built.
CONTAINER_ID_RE = re.compile(r"[0-9a-fA-F]{1,64}\Z")

#: Collector run inside the managed instance by ``argv_attempt_history``.
#: A fixed script (never interpolated with operator input): it walks
#: ``/data/logs/<issue>/<started_at>/`` with the verified name shapes, keeps
#: one record per run directory (even when ``attempt.json`` is missing or
#: unparsable, so the Attempt log stays reachable), flags whether
#: ``agent_output.json`` exists, reads the active checkpoint for the
#: in-progress attempt, and prints one JSON document. ``/data/logs`` itself
#: holds the paths, so no raw path ever appears in the argv.
HISTORY_SCRIPT = """\
import json
import os
import re

BASE = "/data/logs"
STATE = "/data/state/attempt.json"
ISSUE_RE = re.compile(r"[0-9]+\\Z")
STARTED_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\\.[0-9]+Z\\Z")
MAX_ATTEMPT_BYTES = 1000000
MAX_STATE_BYTES = 65536


def read_capped(path, limit):
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data


out = {"layout": "attempt-logs/v1", "attempts": [], "active_started_at": None, "unreadable": 0}
try:
    issues = sorted(os.listdir(BASE))
except OSError:
    print(json.dumps({"layout": "unknown", "reason": "missing /data/logs", "attempts": []}))
    raise SystemExit(0)
for issue in issues:
    if not ISSUE_RE.match(issue):
        continue
    issue_dir = os.path.join(BASE, issue)
    if not os.path.isdir(issue_dir):
        continue
    try:
        started_names = sorted(os.listdir(issue_dir))
    except OSError:
        out["unreadable"] += 1
        continue
    for started in started_names:
        if not STARTED_RE.match(started):
            continue
        run_dir = os.path.join(issue_dir, started)
        path = os.path.join(run_dir, "attempt.json")
        try:
            record = json.loads(read_capped(path, MAX_ATTEMPT_BYTES).decode("utf-8"))
        except (OSError, ValueError):
            out["unreadable"] += 1
            record = None
        if record is not None and not isinstance(record, dict):
            out["unreadable"] += 1
            record = None
        has_events = os.path.isfile(os.path.join(run_dir, "agent_output.json"))
        out["attempts"].append(
            {
                "issue": int(issue),
                "started": started,
                "attempt": record,
                "has_events": has_events,
            }
        )
try:
    state = json.loads(read_capped(STATE, MAX_STATE_BYTES).decode("utf-8"))
    if isinstance(state, dict) and isinstance(state.get("started_at"), str):
        out["active_started_at"] = state["started_at"]
except (OSError, ValueError):
    pass
print(json.dumps(out))
"""

#: Layout marker the per-attempt events collector stamps on its output.
ATTEMPT_EVENTS_LAYOUT = "attempt-events/v1"

#: Layout marker the per-attempt full-log collector stamps on its output.
ATTEMPT_LOG_LAYOUT = "attempt-log/v1"

#: Layout marker the per-attempt tail collector stamps on its output: the
#: newest events of the same stream with the full count, so ``seq`` stays
#: correct past the head cap.
ATTEMPT_LOG_TAIL_LAYOUT = "attempt-log-tail/v1"

#: Cap on the ``agent_output.json`` bytes the full-log collector reads: the
#: page shows the first events with a truncation notice past this size.
LOG_STREAM_CAP = 4 * 1024 * 1024

#: Cap on the ``agent_output.json`` tail bytes the tail collector reads: the
#: last bytes aligned to whole lines, so the Activity widget sees the newest
#: events even past the head cap. Counting the full stream's non-blank lines
#: is a chunked binary scan (no extra memory); the parsed tail stays bounded
#: by this cap and the read by ``log_timeout`` like the other collectors.
LOG_TAIL_CAP = 512 * 1024

#: Default bound for one Attempt log read (bigger payloads than telemetry).
LOG_EXEC_TIMEOUT = 15.0

#: Default bound for one Control exec. Control execs wait on the agent's own
#: socket (up to 10 s), so the dashboard-side bound must stay above it;
#: anything smaller would turn every slow acceptance into "Outcome unknown".
DEFAULT_CONTROL_EXEC_TIMEOUT = 15.0

#: A control exec timeout at or below this is a startup error.
MIN_CONTROL_EXEC_TIMEOUT = 10.0

#: At most this many Attempt log operations run at once; the semaphore lives
#: on the gateway, separate from the poll cycle's ``max_concurrent_execs``.
LOG_MAX_CONCURRENT = 4

#: Collector run inside the managed instance by ``argv_attempt_log``.
#: A fixed script (never interpolated with operator input): the attempt
#: reference travels as two argv arguments that the script re-validates
#: with the verified name shapes before joining any path, so the daemon's
#: ``..`` resolution cannot escape ``/data/logs``. It reads the attempt's
#: ``attempt.json`` summary (``None`` when missing: in progress or crashed)
#: and the full ordered ``agent_output.json`` event stream up to
#: :data:`LOG_STREAM_CAP` bytes. Lines that do not parse become synthetic
#: ``unparsable_line`` WARNING rows inline, so row numbers keep matching the
#: file; past the cap the head is kept with ``truncated`` set and the true
#: ``file_size`` reported for the notice.
ATTEMPT_LOG_SCRIPT = """\
import json
import os
import re
import sys

BASE = "/data/logs"
ISSUE_RE = re.compile(r"[0-9]+\\Z")
STARTED_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\\.[0-9]+Z\\Z")
MAX_ATTEMPT_BYTES = 1000000
MAX_EVENTS_BYTES = 4194304


def read_capped(path, limit):
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data


def unknown(reason):
    print(json.dumps({"layout": "unknown", "reason": reason}))
    raise SystemExit(0)


args = sys.argv[1:]
if len(args) != 2:
    unknown("expected issue and started arguments")
issue, started = args
if not ISSUE_RE.match(issue) or not STARTED_RE.match(started):
    unknown("invalid attempt reference")
if not os.path.isdir(BASE):
    unknown("missing /data/logs")
attempt_dir = os.path.join(BASE, issue, started)
attempt = None
unreadable = 0
try:
    record = json.loads(
        read_capped(os.path.join(attempt_dir, "attempt.json"), MAX_ATTEMPT_BYTES).decode(
            "utf-8"
        )
    )
except OSError:
    pass
except ValueError:
    unreadable += 1
else:
    if isinstance(record, dict):
        attempt = record
    else:
        unreadable += 1
events = []
total_events = 0
truncated = False
file_size = 0
events_path = os.path.join(attempt_dir, "agent_output.json")
try:
    file_size = os.path.getsize(events_path)
except OSError:
    pass
else:
    try:
        raw = read_capped(events_path, MAX_EVENTS_BYTES).decode("utf-8")
    except ValueError:
        truncated = True
        with open(events_path, "rb") as handle:
            raw = handle.read(MAX_EVENTS_BYTES).decode("utf-8", errors="replace")
    except OSError:
        unreadable += 1
        raw = None
    if raw is not None:
        for line in raw.splitlines():
            if not line.strip():
                continue
            total_events += 1
            try:
                entry = json.loads(line)
            except ValueError:
                events.append(
                    {
                        "timestamp": None,
                        "level": "WARNING",
                        "event": "unparsable_line",
                        "detail": line[:200],
                    }
                )
                continue
            if not isinstance(entry, dict):
                events.append(
                    {
                        "timestamp": None,
                        "level": "WARNING",
                        "event": "unparsable_line",
                        "detail": line[:200],
                    }
                )
                continue
            events.append(
                {
                    "timestamp": entry.get("timestamp"),
                    "level": entry.get("level"),
                    "event": entry.get("event"),
                    "detail": entry.get("detail"),
                }
            )
print(
    json.dumps(
        {
            "layout": "attempt-log/v1",
            "issue": int(issue),
            "started": started,
            "attempt": attempt,
            "events": events,
            "total_events": total_events,
            "unreadable": unreadable,
            "truncated": truncated,
            "file_size": file_size,
        }
    )
)
"""


#: Collector run inside the managed instance by ``argv_attempt_tail_log``.
#: A fixed script (never interpolated with operator input): the attempt
#: reference travels as two argv arguments that the script re-validates
#: with the verified name shapes before joining any path, so the daemon's
#: ``..`` resolution cannot escape ``/data/logs``. It reads the attempt's
#: ``attempt.json`` summary (``None`` when missing: in progress or crashed)
#: and the last :data:`LOG_TAIL_CAP` bytes of the ``agent_output.json``
#: event stream, aligned to whole lines. The full stream's non-blank line
#: count is scanned in binary chunks (bounded memory) so the returned rows
#: carry the file's line numbers in ``total_events``; lines that do not
#: parse become synthetic ``unparsable_line`` WARNING rows inline. Past the
#: cap the tail is kept with ``truncated`` set and the true ``file_size``
#: reported; a small stream returns the whole file untruncated.
ATTEMPT_LOG_TAIL_SCRIPT = """\
import json
import os
import re
import sys

BASE = "/data/logs"
ISSUE_RE = re.compile(r"[0-9]+\\Z")
STARTED_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\\.[0-9]+Z\\Z")
MAX_ATTEMPT_BYTES = 1000000
MAX_TAIL_BYTES = 524288


def read_capped(path, limit):
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data


def unknown(reason):
    print(json.dumps({"layout": "unknown", "reason": reason}))
    raise SystemExit(0)


def parse_line(line):
    if not line.strip():
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return {
            "timestamp": None,
            "level": "WARNING",
            "event": "unparsable_line",
            "detail": line[:200],
        }
    if not isinstance(entry, dict):
        return {
            "timestamp": None,
            "level": "WARNING",
            "event": "unparsable_line",
            "detail": line[:200],
        }
    return {
        "timestamp": entry.get("timestamp"),
        "level": entry.get("level"),
        "event": entry.get("event"),
        "detail": entry.get("detail"),
    }


args = sys.argv[1:]
if len(args) != 2:
    unknown("expected issue and started arguments")
issue, started = args
if not ISSUE_RE.match(issue) or not STARTED_RE.match(started):
    unknown("invalid attempt reference")
if not os.path.isdir(BASE):
    unknown("missing /data/logs")
attempt_dir = os.path.join(BASE, issue, started)
attempt = None
unreadable = 0
try:
    record = json.loads(
        read_capped(os.path.join(attempt_dir, "attempt.json"), MAX_ATTEMPT_BYTES).decode(
            "utf-8"
        )
    )
except OSError:
    pass
except ValueError:
    unreadable += 1
else:
    if isinstance(record, dict):
        attempt = record
    else:
        unreadable += 1
events = []
total_events = 0
truncated = False
file_size = 0
events_path = os.path.join(attempt_dir, "agent_output.json")
try:
    file_size = os.path.getsize(events_path)
except OSError:
    pass
else:
    try:
        with open(events_path, "rb") as handle:
            count = 0
            for raw_line in handle:
                if raw_line.strip():
                    count += 1
        total_events = count
    except OSError:
        unreadable += 1
        total_events = 0
    else:
        if total_events == 0:
            truncated = False
        elif file_size <= MAX_TAIL_BYTES:
            try:
                with open(events_path, "rb") as handle:
                    raw = handle.read().decode("utf-8", errors="replace")
            except OSError:
                unreadable += 1
                raw = None
            if raw is not None:
                for line in raw.splitlines():
                    parsed = parse_line(line)
                    if parsed is not None:
                        events.append(parsed)
            truncated = False
        else:
            truncated = True
            try:
                with open(events_path, "rb") as handle:
                    handle.seek(file_size - MAX_TAIL_BYTES)
                    tail = handle.read()
                with open(events_path, "rb") as handle:
                    handle.seek(file_size - MAX_TAIL_BYTES - 1)
                    prev = handle.read(1)
            except OSError:
                unreadable += 1
                tail = None
                prev = b"\\n"
            if tail is not None:
                lines = tail.decode("utf-8", errors="replace").splitlines()
                if prev != b"\\n" and lines:
                    lines = lines[1:]
                for line in lines:
                    parsed = parse_line(line)
                    if parsed is not None:
                        events.append(parsed)
print(
    json.dumps(
        {
            "layout": "attempt-log-tail/v1",
            "issue": int(issue),
            "started": started,
            "attempt": attempt,
            "events": events,
            "total_events": total_events,
            "unreadable": unreadable,
            "truncated": truncated,
            "file_size": file_size,
        }
    )
)
"""


#: Collector run inside the managed instance by ``argv_attempt_events``.
#: A fixed script (never interpolated with operator input): the attempt
#: reference travels as two argv arguments that the script re-validates
#: with the verified name shapes before joining any path, so the daemon's
#: ``..`` resolution cannot escape ``/data/logs``. It reads the attempt's
#: ``attempt.json`` summary and keeps only the ``agent_output.json`` events
#: the progress chart needs (periodic limit readings plus threshold and
#: handoff events); the full stream never crosses the exec boundary.
ATTEMPT_EVENTS_SCRIPT = """\
import json
import os
import re
import sys

BASE = "/data/logs"
ISSUE_RE = re.compile(r"[0-9]+\\Z")
STARTED_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\\.[0-9]+Z\\Z")
MAX_ATTEMPT_BYTES = 1000000
MAX_EVENTS_BYTES = 2000000
KEEP_EVENTS = frozenset([
    "limits_checked",
    "token_soft_threshold_crossed",
    "token_soft_threshold_subagents_stopped",
    "token_soft_threshold_handoff_note_committed",
])


def read_capped(path, limit):
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data


def unknown(reason):
    print(json.dumps({"layout": "unknown", "reason": reason}))
    raise SystemExit(0)


args = sys.argv[1:]
if len(args) != 2:
    unknown("expected issue and started arguments")
issue, started = args
if not ISSUE_RE.match(issue) or not STARTED_RE.match(started):
    unknown("invalid attempt reference")
if not os.path.isdir(BASE):
    unknown("missing /data/logs")
attempt_dir = os.path.join(BASE, issue, started)
attempt = None
unreadable = 0
try:
    record = json.loads(
        read_capped(os.path.join(attempt_dir, "attempt.json"), MAX_ATTEMPT_BYTES).decode(
            "utf-8"
        )
    )
except (OSError, ValueError):
    unreadable += 1
else:
    if isinstance(record, dict):
        attempt = record
    else:
        unreadable += 1
events = []
total_events = 0
truncated = False
try:
    raw = read_capped(
        os.path.join(attempt_dir, "agent_output.json"), MAX_EVENTS_BYTES
    ).decode("utf-8")
except ValueError:
    truncated = True
except OSError:
    unreadable += 1
else:
    for line in raw.splitlines():
        if not line.strip():
            continue
        total_events += 1
        try:
            entry = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if not isinstance(entry, dict):
            unreadable += 1
            continue
        name = entry.get("event")
        if not isinstance(name, str):
            continue
        if name not in KEEP_EVENTS and "handoff" not in name.lower():
            continue
        events.append(
            {
                "timestamp": entry.get("timestamp"),
                "level": entry.get("level"),
                "event": name,
                "detail": entry.get("detail"),
            }
        )
print(
    json.dumps(
        {
            "layout": "attempt-events/v1",
            "issue": int(issue),
            "started": started,
            "attempt": attempt,
            "events": events,
            "total_events": total_events,
            "unreadable": unreadable,
            "truncated": truncated,
        }
    )
)
"""

#: One attempt reference: digits-only issue plus the UTC start with ``:``
#: (as in ``attempt.json``) or ``-`` (as in the log directory name) and
#: mandatory fractional seconds.
ATTEMPT_ISSUE_RE = re.compile(r"[0-9]+\Z")
ATTEMPT_STARTED_DASH_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\.[0-9]+Z\Z"
)
ATTEMPT_STARTED_COLON_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]+Z\Z"
)


class GatewayError(Exception):
    """A Docker failure with a human-readable reason."""


class DockerNotAvailableError(GatewayError):
    pass


class DiscoveryTimeoutError(GatewayError):
    pass


class TelemetryTimeoutError(GatewayError):
    pass


class AttemptLogTimeoutError(GatewayError):
    pass


class ControlTimeoutError(GatewayError):
    """A control exec outlived ``control_exec_timeout``.

    The ``docker exec`` client was killed and reaped, but ``agentctl``
    may still have committed inside the container, so a timeout means
    "outcome unknown".
    """


class ControlBusyError(GatewayError):
    """Another control exec for the same container ID is already in flight.

    There is no queue: the caller reports this at once and never retries
    on its own.
    """


@dataclass(frozen=True)
class TelemetryExec:
    """One finished ``docker exec``: raw stdout plus the exit code."""

    stdout: bytes
    returncode: int


@dataclass(frozen=True)
class ControlExec:
    """One finished control exec: raw stdout, raw stderr, plus the exit code.

    Exit codes are reported, never raised: the caller classifies each exec.
    """

    stdout: bytes
    stderr: bytes
    returncode: int


@dataclass(frozen=True)
class ManagedInstance:
    """One managed instance (agent container) seen by discovery.

    ``name`` is the dashboard address: the ``instance`` label for a valid
    contract instance, else the container name. ``path`` is ``legacy`` or
    ``contract`` (ADR 0014); the contract label wins when a container
    carries both. ``note`` explains why a row is never polled: a
    misconfigured contract container (bad instance name, missing or
    privileged exec user) or a duplicated address. ``duplicate`` is true
    when another container shares the address.
    """

    name: str
    container_id: str
    raw_state: str
    path: str = LEGACY_PATH
    instance: str | None = None
    exec_user: str | None = None
    backend: str | None = None
    note: str | None = None
    duplicate: bool = False

    @property
    def state(self) -> str:
        """Container state as shown in the fleet table: running / not running."""
        return "running" if self.raw_state.strip().lower() == "running" else "not running"


def validate_exec_user(exec_user: str) -> str:
    """Return the ``docker exec --user`` for a contract instance, else raise.

    The label must name a non-root user: empty, whitespace-carrying,
    ``root`` and ``0`` are all rejected before any argv exists, and the
    row is shown as misconfigured instead of polled.
    """
    if (
        not isinstance(exec_user, str)
        or not exec_user
        or any(char.isspace() for char in exec_user)
        or exec_user in ("root", "0")
    ):
        raise ValueError(f"invalid exec user: {exec_user!r}")
    return exec_user


def _argv_list_instances_for_label(label: str) -> list[str]:
    """Argv for one discovery call listing containers carrying one label."""
    return [
        "docker",
        "ps",
        "-a",
        "--filter",
        f"label={label}",
        "--format",
        PS_FORMAT,
    ]


def argv_list_instances() -> list[list[str]]:
    """Argv lists for discovery: list agent containers, running or exited.

    One ``docker ps -a`` call per label (the legacy role label and the
    contract label). Docker ANDs repeated ``label`` filters on a single
    ``docker ps`` call, so one call with both filters would list only
    containers carrying both labels; separate calls list containers
    carrying either label. The contract label wins per container (see
    :func:`parse_ps_output`); callers merge rows by container ID before
    parsing so a container carrying both labels yields one contract row.
    """
    return [
        _argv_list_instances_for_label(AGENT_ROLE_LABEL),
        _argv_list_instances_for_label(CONTRACT_LABEL),
    ]


def argv_telemetry(container_id: str) -> list[str]:
    """Argv for one telemetry exec, addressed by container ID, never by name."""
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        AGENTCTL_PATH,
        "telemetry",
        "--json",
    ]


def validate_container_id(container_id: str) -> str:
    """Return the container ID when it is a hex Docker ID, else raise.

    The gateway never addresses containers by name, so the argv carries only
    this validated value plus fixed constants: no shell, no raw paths.
    """
    if not isinstance(container_id, str) or not CONTAINER_ID_RE.fullmatch(container_id):
        raise ValueError(f"invalid container id: {container_id!r}")
    return container_id


#: Control actions the dashboard can send to a live managed instance: the
#: agent's command kinds, so the same key names a Control action, a
#: ``control.commands`` record and a Control audit entry.
CONTROL_ACTIONS = frozenset({"stop", "stop_after", "resume", "handoff", "next_issue"})

#: Contract-path Control actions the dashboard offers on live contract
#: instances: the two core mutations plus the capability-gated ones (spec
#: "Control actions (contract path)"). ``stop_after`` needs the
#: ``stop-after`` capability, ``next_issue`` needs ``next-issue`` and
#: ``handoff`` needs ``operator-handoff``; unadvertised actions are hidden.
#: Recovery and errors-reset operations are never offered.
CONTRACT_CONTROL_ACTIONS = frozenset(
    {"stop", "stop_after", "resume", "handoff", "next_issue"}
)

#: ``stop --after`` takes 1-99 attempts, no leading zeros.
CONTROL_N_RE = re.compile(r"[1-9][0-9]?\Z")

#: ``stop --after`` on the contract path takes 1-999 attempts, no leading
#: zeros (the contract range; the legacy path keeps 1-99).
CONTRACT_N_RE = re.compile(r"[1-9][0-9]{0,2}\Z")
MAX_CONTRACT_N = 999

#: ``next issue`` takes an int32 issue number, no leading zeros.
CONTROL_ISSUE_RE = re.compile(r"[1-9][0-9]{0,9}\Z")
MAX_CONTROL_ISSUE = 2147483647

#: The only request IDs the dashboard sends: ``dash-`` plus 16 lowercase hex.
REQUEST_ID_RE = re.compile(r"dash-[0-9a-f]{16}\Z")

#: ``owner/name`` the confirmation form carried, passed to ``agentctl`` as
#: ``--expect-repo`` when the agent supports the guard.
EXPECT_REPO_RE = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}\Z")


def validate_control_action(action: str) -> str:
    """Return the action key when it names a Control action, else raise.

    The check runs in the route layer first and again inside the ``argv_*``
    functions (the gateway does not trust its caller). Uses only full
    matches; a failure raises :class:`ValueError` before any argv exists.
    """
    if not isinstance(action, str) or action not in CONTROL_ACTIONS:
        raise ValueError(f"invalid control action: {action!r}")
    return action


def _validate_control_int(
    value: int | str, pattern: re.Pattern[str], maximum: int, name: str
) -> int:
    """Shared shape behind the Control integer validators (no leading zeros).

    Accepts an int or its decimal text; anything else (empty, leading zero,
    sign, whitespace, out of range, non-ASCII digits) raises
    :class:`ValueError` before any argv exists.
    """
    if isinstance(value, bool):
        raise ValueError(f"invalid {name}: {value!r}")
    if isinstance(value, int):
        if 1 <= value <= maximum:
            return value
        raise ValueError(f"invalid {name}: {value!r}")
    if isinstance(value, str) and pattern.fullmatch(value) is not None:
        number = int(value)
        if number <= maximum:
            return number
    raise ValueError(f"invalid {name}: {value!r}")


def validate_control_n(n: int | str) -> int:
    """Return the ``stop --after`` attempt count (1-99), else raise."""
    return _validate_control_int(n, CONTROL_N_RE, 99, "attempts before stopping")


def validate_contract_n(n: int | str) -> int:
    """Return the contract ``stop --after`` attempt count (1-999), else raise.

    The legacy path keeps 1-99; only the contract path accepts up to 999.
    """
    return _validate_control_int(
        n, CONTRACT_N_RE, MAX_CONTRACT_N, "attempts before stopping"
    )


def validate_control_issue(issue: int | str) -> int:
    """Return the ``next issue`` issue number (at most 2147483647), else raise."""
    return _validate_control_int(
        issue, CONTROL_ISSUE_RE, MAX_CONTROL_ISSUE, "issue number"
    )


def validate_request_id(request_id: str) -> str:
    """Return the request ID when it is a ``dash-`` ID the dashboard sent.

    Anything else (empty, wrong prefix, wrong length or alphabet, sign,
    whitespace, an extra ``=``/``--``) raises :class:`ValueError` before
    any argv exists.
    """
    if not isinstance(request_id, str) or REQUEST_ID_RE.fullmatch(request_id) is None:
        raise ValueError(f"invalid request id: {request_id!r}")
    return request_id


def validate_expect_repo(expect_repo: str) -> str:
    """Return the expected ``owner/name`` repository, else raise.

    Anything else (empty, missing slash, whitespace, an extra ``=``/``--``
    flag shape) raises :class:`ValueError` before any argv exists.
    """
    if not isinstance(expect_repo, str) or EXPECT_REPO_RE.fullmatch(expect_repo) is None:
        raise ValueError(f"invalid expected repository: {expect_repo!r}")
    return expect_repo


def argv_control(
    container_id: str,
    action: str,
    *,
    request_id: str,
    n: int | str | None = None,
    issue: int | str | None = None,
    expect_repo: str | None = None,
) -> list[str]:
    """Argv for one Control action exec, addressed by container ID, never name.

    Every value is validated first (the gateway does not trust its caller):
    a bad value raises :class:`ValueError` before any argv exists. Each of
    ``--request-id=<id>`` and ``--expect-repo=<value>`` is a single argv
    element, and ``--expect-repo`` is always last when given. Runs as
    ``--user agent`` like telemetry and calls ``agentctl`` by absolute path.
    """
    validate_container_id(container_id)
    validate_control_action(action)
    validate_request_id(request_id)
    if action == "stop_after":
        tail = ["stop", "--after", str(validate_control_n(n)), f"--request-id={request_id}"]
    elif action == "next_issue":
        tail = [
            "next",
            "issue",
            str(validate_control_issue(issue)),
            f"--request-id={request_id}",
        ]
    else:
        if n is not None or issue is not None:
            raise ValueError(f"control action {action!r} takes no parameter")
        if action == "stop":
            tail = ["stop", f"--request-id={request_id}"]
        elif action == "resume":
            tail = ["resume", f"--request-id={request_id}"]
        else:  # handoff
            tail = ["handoff", "now", f"--request-id={request_id}"]
    if expect_repo is not None:
        validate_expect_repo(expect_repo)
        tail.append(f"--expect-repo={expect_repo}")
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        AGENTCTL_PATH,
        *tail,
    ]


def argv_command_status(container_id: str, request_id: str) -> list[str]:
    """Argv for one read-only ``agentctl command <id>`` status exec.

    Both values are validated first: a bad value raises :class:`ValueError`
    before any argv exists. Runs as ``--user agent`` and calls ``agentctl``
    by absolute path, like every other exec.
    """
    validate_container_id(container_id)
    validate_request_id(request_id)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        AGENTCTL_PATH,
        "command",
        request_id,
    ]


def argv_contract_mutation(
    action: str,
    request_id: str,
    expect_repo: str,
    *,
    n: int | str | None = None,
    issue: int | str | None = None,
) -> list[str]:
    """Agentctl argv for one contract mutation.

    The shape is pinned with space-separated flags (contract section 3.1),
    and ``--expect-repo`` is always present:

    - ``stop`` / ``resume``: ``[action, "--request-id", id, "--expect-repo",
      repo]``;
    - ``stop_after``: ``["stop", "--after", N, "--request-id", id,
      "--expect-repo", repo]`` with N in 1-999;
    - ``next_issue``: ``["next", "issue", I, "--request-id", id,
      "--expect-repo", repo]``;
    - ``handoff``: ``["handoff", "now", "--request-id", id, "--expect-repo",
      repo]``.

    The request ID must fit the contract pattern (``dash-`` IDs the
    dashboard generates do); the repository must be ``owner/name``. A bad
    value raises :class:`ValueError` before any argv exists.
    """
    from .contract_reply import validate_contract_request_id

    if not isinstance(action, str) or action not in CONTRACT_CONTROL_ACTIONS:
        raise ValueError(f"invalid contract control action: {action!r}")
    validate_contract_request_id(request_id)
    if action == "stop_after":
        tail = ["stop", "--after", str(validate_contract_n(n))]
    elif action == "next_issue":
        tail = ["next", "issue", str(validate_control_issue(issue))]
    elif action == "handoff":
        if n is not None or issue is not None:
            raise ValueError(f"contract control action {action!r} takes no parameter")
        tail = ["handoff", "now"]
    else:
        if n is not None or issue is not None:
            raise ValueError(f"contract control action {action!r} takes no parameter")
        tail = [action]
    validate_expect_repo(expect_repo)
    return [*tail, "--request-id", request_id, "--expect-repo", expect_repo]


def argv_contract_command(request_id: str) -> list[str]:
    """Agentctl argv for one read-only contract ``command <id>`` check.

    The shape is pinned: ``["command", id]`` with the request ID as a
    positional. A bad value raises :class:`ValueError` before any argv
    exists.
    """
    from .contract_reply import validate_contract_request_id

    validate_contract_request_id(request_id)
    return ["command", request_id]


def argv_contract_exec(
    container_id: str, agentctl_argv: Sequence[str], *, exec_user: str = AGENT_USER
) -> list[str]:
    """Argv for one contract ``agentctl`` exec, addressed by container ID.

    The agent call is ``agentctl --contract 1 ...`` (contract section 3.1,
    no TTY): the library builds this shape inline in its blocking executor,
    which the gateway cannot use, so the gateway builds it here from the
    section and the ADR records that choice. ``agentctl_argv`` is the
    operation argv (``["status"]``, ``["stop", "--request-id=..."]``, ...):
    a non-empty list of non-empty strings that must not already carry
    ``--contract``. Every value is validated first, so a bad value raises
    :class:`ValueError` before any argv exists.
    """
    validate_container_id(container_id)
    if (
        not isinstance(exec_user, str)
        or not exec_user
        or any(char.isspace() for char in exec_user)
    ):
        raise ValueError(f"invalid exec user: {exec_user!r}")
    if isinstance(agentctl_argv, (str, bytes)) or not isinstance(
        agentctl_argv, Sequence
    ):
        raise ValueError(f"invalid contract argv: {agentctl_argv!r}")
    parts = list(agentctl_argv)
    if not parts or any(not isinstance(part, str) or not part for part in parts):
        raise ValueError(f"invalid contract argv: {agentctl_argv!r}")
    if any(part == "--contract" or part.startswith("--contract=") for part in parts):
        raise ValueError(
            "invalid contract argv: the gateway adds '--contract <major>' itself"
        )
    return [
        "docker",
        "exec",
        "--user",
        exec_user,
        container_id,
        AGENTCTL_PATH,
        "--contract",
        str(CONTRACT_MAJOR),
        *parts,
    ]


def argv_contract_attempts_list(
    limit: int = 100, before: str | None = None
) -> list[str]:
    """Agentctl argv for one ``attempts list`` page (without ``--contract``).

    ``limit`` is the page size (a positive int); ``before`` is the opaque
    server cursor for the next page (a non-empty string without whitespace),
    or ``None`` for the first page. Anything else raises :class:`ValueError`
    before any argv exists, so the gateway only ever sends the pinned
    ``attempts list --limit 100 [--before <cursor>]`` shape.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"invalid attempts list limit: {limit!r}")
    if before is not None:
        if not isinstance(before, str) or not before:
            raise ValueError(f"invalid attempts list cursor: {before!r}")
        if any(char.isspace() for char in before):
            raise ValueError(f"invalid attempts list cursor: {before!r}")
    argv = ["attempts", "list", "--limit", str(limit)]
    if before is not None:
        argv += ["--before", before]
    return argv


def argv_contract_attempts_show(attempt_id: str) -> list[str]:
    """Agentctl argv for one ``attempts show`` header (without ``--contract``).

    ``attempt_id`` is the opaque Attempt ID the instance listed: a
    non-empty string within the length bound, with no leading ``-`` and
    no control characters. Anything else raises :class:`ValueError` before
    any argv exists, so the gateway only ever sends the pinned
    ``attempts show <attempt-id>`` shape.
    """
    from .contract_attempt import validate_attempt_id_shape

    validate_attempt_id_shape(attempt_id)
    return ["attempts", "show", attempt_id]


def argv_contract_attempts_export(attempt_id: str, path: str) -> list[str]:
    """Agentctl argv for one ``attempts export`` member (without ``--contract``).

    ``attempt_id`` follows the same shape rule as
    :func:`argv_contract_attempts_show`; ``path`` is the relative archive
    member (no leading ``/``, no ``..`` segment). Anything else raises
    :class:`ValueError` before any argv exists, so the gateway only ever
    sends the pinned ``attempts export <attempt-id> --path <path>`` shape.
    """
    from .contract_attempt import validate_attempt_id_shape, validate_export_path

    validate_attempt_id_shape(attempt_id)
    validate_export_path(path)
    return ["attempts", "export", attempt_id, "--path", path]


#: Most archive members one ``attempts export`` may name (the Activity
#: widget reads at most the running call, the last call, its response and
#: the last model message in one exec; ADR 0017).
MAX_EXPORT_MEMBERS = 4


def argv_contract_attempts_export_members(
    attempt_id: str, paths: Sequence[str]
) -> list[str]:
    """Agentctl argv for one ``attempts export`` of several members.

    The contract grammar is ``attempts export <id> [--path <path>]...``; this
    sends ``attempts export <attempt-id> --path <p1> [--path <p2>]...`` for
    1 to :data:`MAX_EXPORT_MEMBERS` distinct relative paths, each checked
    like :func:`argv_contract_attempts_export`. Anything else raises
    :class:`ValueError` before any argv exists.
    """
    from .contract_attempt import validate_attempt_id_shape, validate_export_path

    validate_attempt_id_shape(attempt_id)
    if isinstance(paths, str):
        raise ValueError("export paths must be a sequence of paths, not a string")
    members = list(paths)
    if not 1 <= len(members) <= MAX_EXPORT_MEMBERS:
        raise ValueError(
            f"export needs 1 to {MAX_EXPORT_MEMBERS} paths, got {len(members)}"
        )
    if len(set(members)) != len(members):
        raise ValueError("export paths must be distinct")
    argv = ["attempts", "export", attempt_id]
    for path in members:
        validate_export_path(path)
        argv += ["--path", path]
    return argv


def argv_attempt_history(container_id: str) -> list[str]:
    """Argv for one Attempt log history exec: every attempt summary at once.

    A single ``docker exec`` runs the fixed :data:`HISTORY_SCRIPT` with the
    instance's Python; the only variable part is the validated container ID.
    """
    validate_container_id(container_id)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        "python",
        "-c",
        HISTORY_SCRIPT,
    ]


def validate_attempt_ref(issue: int | str, started: str) -> tuple[int, str]:
    """Validate one attempt reference; return ``(issue, dash-form started)``.

    ``issue`` is digits (or a non-negative int); ``started`` is the UTC
    start either as in ``attempt.json`` (``:``) or as in the log directory
    name (``-``). Anything else raises :class:`ValueError` before an argv
    is built, so no raw path ever reaches Docker.
    """
    if isinstance(issue, bool):
        raise ValueError(f"invalid issue: {issue!r}")
    if isinstance(issue, int):
        if issue < 0:
            raise ValueError(f"invalid issue: {issue!r}")
        number = issue
    elif isinstance(issue, str) and ATTEMPT_ISSUE_RE.fullmatch(issue):
        number = int(issue)
    else:
        raise ValueError(f"invalid issue: {issue!r}")
    if not isinstance(started, str):
        raise ValueError(f"invalid attempt start: {started!r}")
    if ATTEMPT_STARTED_COLON_RE.fullmatch(started):
        date, clock = started.split("T", 1)
        dash = f"{date}T{clock.replace(':', '-')}"
    elif ATTEMPT_STARTED_DASH_RE.fullmatch(started):
        dash = started
    else:
        raise ValueError(f"invalid attempt start: {started!r}")
    return number, dash


def argv_attempt_events(container_id: str, issue: int | str, started: str) -> list[str]:
    """Argv for one Attempt log events exec: a single attempt's kept events.

    A single ``docker exec`` runs the fixed :data:`ATTEMPT_EVENTS_SCRIPT`
    with the instance's Python; besides the validated container ID the only
    variable parts are the validated attempt reference (issue digits plus
    the dash-form start), passed as plain argv arguments, never a path.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        "python",
        "-c",
        ATTEMPT_EVENTS_SCRIPT,
        str(number),
        dash_started,
    ]


def _misconfigured_note(instance: str, exec_user: str) -> str | None:
    """The misconfiguration reason for a contract row, or none when valid.

    Only the three dashboard-side misconfigurations are reported here: a
    malformed instance name, a missing exec user, and a privileged exec
    user (``root`` or ``0``). Anything deeper (a wrong contract major, an
    agent that does not answer) is the producer's authority at poll time.
    """
    from agent_operator_contract import documents

    if documents.validate_instance_name(instance) != []:
        return f"misconfigured contract instance: invalid instance name {instance!r}"
    if not exec_user:
        return "misconfigured contract instance: missing exec-user label"
    try:
        validate_exec_user(exec_user)
    except ValueError:
        return f"misconfigured contract instance: invalid exec user {exec_user!r}"
    return None


def parse_ps_output(output: str) -> list[ManagedInstance]:
    """Parse ``docker ps --format`` rows from :data:`PS_FORMAT`.

    Compose one-off containers and the dashboard's own Offline Read helper
    containers (marker label) are ignored. A row carrying the contract
    label takes the contract path (the contract label wins over the legacy
    role label); every other row keeps the legacy path. A contract row
    with a malformed instance name, a missing exec user, or a privileged
    exec user is kept as a misconfigured row that is never polled. Rows
    sharing one address — including a legacy container name equal to a
    contract instance name — are all marked duplicated and never polled.
    """
    instances: list[ManagedInstance] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 9:
            continue
        (
            container_id,
            name,
            raw_state,
            oneoff,
            contract,
            instance,
            exec_user,
            backend,
            offline_marker,
        ) = (p.strip() for p in parts)
        if oneoff == "True" or offline_marker != "":
            continue
        name = name.removeprefix("/")
        if not name:
            continue
        if contract == "":
            instances.append(
                ManagedInstance(
                    name=name, container_id=container_id, raw_state=raw_state
                )
            )
            continue
        note = _misconfigured_note(instance, exec_user)
        address = instance if note is None else name
        instances.append(
            ManagedInstance(
                name=address,
                container_id=container_id,
                raw_state=raw_state,
                path=CONTRACT_PATH,
                instance=instance or None,
                exec_user=exec_user or None,
                backend=backend or None,
                note=note,
            )
        )
    counts: dict[str, int] = {}
    for inst in instances:
        counts[inst.name] = counts.get(inst.name, 0) + 1
    if any(count > 1 for count in counts.values()):
        marked: list[ManagedInstance] = []
        for inst in instances:
            if counts[inst.name] > 1:
                marked.append(
                    ManagedInstance(
                        name=inst.name,
                        container_id=inst.container_id,
                        raw_state=inst.raw_state,
                        path=inst.path,
                        instance=inst.instance,
                        exec_user=inst.exec_user,
                        backend=inst.backend,
                        note=(
                            inst.note
                            or f"duplicated instance address {inst.name!r}: "
                            "another container carries this address; "
                            "neither is polled"
                        ),
                        duplicate=True,
                    )
                )
            else:
                marked.append(inst)
        return marked
    return instances


def argv_attempt_log(container_id: str, issue: int | str, started: str) -> list[str]:
    """Argv for one Attempt log read: a single attempt's full event stream.

    A single ``docker exec`` runs the fixed :data:`ATTEMPT_LOG_SCRIPT`
    with the instance's Python; besides the validated container ID the only
    variable parts are the validated attempt reference (issue digits plus
    the dash-form start), passed as plain argv arguments, never a path.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        "python",
        "-c",
        ATTEMPT_LOG_SCRIPT,
        str(number),
        dash_started,
    ]


def argv_attempt_tail_log(
    container_id: str, issue: int | str, started: str
) -> list[str]:
    """Argv for one Attempt log tail read: a single attempt's newest events.

    A single ``docker exec`` runs the fixed :data:`ATTEMPT_LOG_TAIL_SCRIPT`
    with the instance's Python; besides the validated container ID the only
    variable parts are the validated attempt reference (issue digits plus
    the dash-form start), passed as plain argv arguments, never a path.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        "python",
        "-c",
        ATTEMPT_LOG_TAIL_SCRIPT,
        str(number),
        dash_started,
    ]


def argv_list_run_files(
    container_id: str, issue: int | str, started: str
) -> list[str]:
    """Argv for one Attempt log run listing: the file names in a single run.

    A single ``docker exec`` runs ``ls -1`` on the run directory; besides the
    validated container ID the only variable parts are the validated attempt
    reference (issue digits plus the dash-form start), joined into the path
    inside the gateway, never from the request. No shell.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    return [
        "docker",
        "exec",
        "--user",
        AGENT_USER,
        container_id,
        "ls",
        "-1",
        f"/data/logs/{number}/{dash_started}",
    ]


#: Evidence files an Attempt log event points at: numbered tool call, tool
#: result and model response files. ``agent_output.json`` and
#: ``attempt.json`` are readable too (the stream download and the header),
#: as are the setup/baseline/check command logs.
EVIDENCE_FILE_RE = re.compile(
    r"\d{4,}_(tool_call\.json|tool_result\.json|model_response\.txt)\Z"
)
COMMAND_LOG_RE = re.compile(r"(setup|baseline_check|check)_(stdout|stderr)\.log\Z")

#: Single files readable by name, besides the numbered Evidence files.
SINGLE_LOG_FILES = frozenset({"agent_output.json", "attempt.json"})

#: Cap on an Evidence file or command log preview: the fragment shows the
#: first bytes with a truncation notice past this size.
EVIDENCE_PREVIEW_CAP = 256 * 1024

#: One tar header block; the member header gives the file's total size.
_TAR_BLOCK = 512

#: A tar end-of-archive marker: two zero blocks, one suffices to reject.
_ZERO_BLOCK = b"\0" * _TAR_BLOCK


def validate_log_file(filename: str) -> str:
    """Return the file name when it is on the read allow-list, else raise.

    The check runs in the route layer before the gateway is called and again
    here (defence in depth: the gateway must not trust its caller, because
    ``docker cp`` resolves ``..`` and there is no other barrier). A name that
    fails gives 404 in the route or :class:`ValueError` here; it never
    reaches argv. ``transcripts/`` and everything under ``/data/state`` stay
    unreachable, deliberately. Uses :func:`re.fullmatch`, never ``match``
    with ``$``.
    """
    if (
        isinstance(filename, str)
        and filename
        and (
            EVIDENCE_FILE_RE.fullmatch(filename) is not None
            or filename in SINGLE_LOG_FILES
            or COMMAND_LOG_RE.fullmatch(filename) is not None
        )
    ):
        return filename
    raise ValueError(f"invalid log file: {filename!r}")


def argv_read_file(
    container_id: str, issue: int | str, started: str, filename: str
) -> list[str]:
    """Argv for one Evidence file read: ``docker cp`` streams a tar archive.

    The validated attempt reference and file name are joined into the source
    path inside the gateway; no raw path ever comes from the request. Never
    ``-L``, never a directory.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    validate_log_file(filename)
    return [
        "docker",
        "cp",
        f"{container_id}:/data/logs/{number}/{dash_started}/{filename}",
        "-",
    ]


def argv_copy_logs(container_id: str) -> list[str]:
    """Argv for one stopped-instance Attempt log list: ``docker cp`` of ``/data/logs``.

    The copy streams a tar archive of the whole logs tree; the dashboard
    parses it without executing anything inside the container, so this read
    works on stopped containers where ``docker exec`` fails. Besides the
    validated container ID the argv carries only the fixed source path and
    ``-``: no shell, no raw path, and the tar member names are re-validated
    during parsing, never used in argv.
    """
    validate_container_id(container_id)
    return [
        "docker",
        "cp",
        f"{container_id}:/data/logs",
        "-",
    ]


def argv_copy_run(container_id: str, issue: int | str, started: str) -> list[str]:
    """Argv for one stopped-instance attempt read: ``docker cp`` of a run directory.

    The copy streams a tar archive of the single run directory; the dashboard
    parses ``attempt.json`` and ``agent_output.json`` out of it with the same
    caps and tolerance as the running-instance exec collectors, so this read
    works on stopped containers where ``docker exec`` fails. Besides the
    validated container ID the only variable parts are the validated attempt
    reference (issue digits plus the dash-form start), joined into the source
    path inside the gateway, never from the request. Never ``-L``.
    """
    validate_container_id(container_id)
    number, dash_started = validate_attempt_ref(issue, started)
    return [
        "docker",
        "cp",
        f"{container_id}:/data/logs/{number}/{dash_started}",
        "-",
    ]


#: Offline Read for stopped contract instances (spec sections 3.2 and 12,
#: ADR 0014): the stopped container is never started. The dashboard
#: re-inspects it (``docker inspect``) and runs its image as a throwaway
#: helper (``docker run --rm``) with no network (``--network none``), every
#: ``type=volume`` mount re-mounted read-only at the same destination, and
#: ``agentctl --contract 1 --offline status`` as the entrypoint command. A
#: running container is never read offline: the live engine owns the volume.
#: Bind mounts are never re-mounted (only durable named volumes cross into
#: the helper); ephemeral mount types carry no durable state and are skipped
#: too.

#: A stopped image ID is the daemon's content digest, never a tag.
OFFLINE_IMAGE_RE = re.compile(r"sha256:[0-9a-fA-F]{64}\Z")

#: A durable volume name crossing into the helper: no comma (the ``--mount``
#: flag is comma-separated), no path separator, no whitespace.
OFFLINE_VOLUME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")

#: A dashboard-generated helper container name: a valid Docker container name
#: (never a shell, so the argv carries only this validated value).
OFFLINE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")

#: Container statuses with no live engine (spec section 12): any other
#: status (``paused``, ``restarting``, ``removing``, or an unrecognized
#: value) keeps the Offline Read refused, as does a missing state.
OFFLINE_STOPPED_STATUSES = frozenset({"created", "dead", "exited"})

#: Bound for the best-effort ``docker rm -f`` of a timed-out helper: the
#: original timeout still raises, whatever the cleanup does.
OFFLINE_CLEANUP_TIMEOUT = 5.0


@dataclass(frozen=True)
class OfflineMount:
    """One durable volume re-mounted read-only into the Offline Read helper."""

    source: str
    destination: str


@dataclass(frozen=True)
class OfflineInspect:
    """What ``docker inspect`` says about one stopped container.

    ``running`` is true unless the container is explicitly stopped (an
    unknown or missing state reads as running: the read is refused rather
    than risk the live engine's volume). ``finished_at`` is the daemon's
    ``State.FinishedAt`` reading (``""`` when the daemon reports none); the
    poll loop keys one Offline Read per stop on it. ``image`` is the raw
    digest and ``mounts`` holds only the ``type=volume`` mounts.
    """

    running: bool
    finished_at: str
    image: str
    mounts: tuple[OfflineMount, ...]


def validate_offline_image(image: str) -> str:
    """Return the stopped image's digest, or raise before any argv exists.

    Only a ``sha256:<hex>`` digest is accepted: a tag (or anything else) is
    not a stable identity for the helper to run.
    """
    if not isinstance(image, str) or OFFLINE_IMAGE_RE.fullmatch(image) is None:
        raise ValueError(f"invalid offline image: {image!r}")
    return image


def validate_offline_volume_name(name: str) -> str:
    """Return the volume name crossing into the helper, or raise.

    The name lands in a comma-separated ``--mount`` value, so anything that
    could split the value (a comma, a slash, whitespace) is rejected before
    any argv exists.
    """
    if not isinstance(name, str) or OFFLINE_VOLUME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid offline volume name: {name!r}")
    return name


def validate_offline_destination(destination: str) -> str:
    """Return the helper's mount destination, or raise before any argv exists.

    The destination lands in a comma-separated ``--mount`` value at the same
    path the stopped container used, so it must be absolute with no comma
    and no whitespace.
    """
    if (
        not isinstance(destination, str)
        or not destination
        or not destination.startswith("/")
        or "," in destination
        or any(char.isspace() for char in destination)
    ):
        raise ValueError(f"invalid offline mount destination: {destination!r}")
    return destination


def validate_offline_helper_name(helper_name: str) -> str:
    """Return the helper container name, or raise before any argv exists.

    The name is interpolated into the ``docker run`` argv and the
    best-effort ``docker rm -f`` cleanup, so only valid Docker container
    names pass.
    """
    if not isinstance(helper_name, str) or OFFLINE_NAME_RE.fullmatch(helper_name) is None:
        raise ValueError(f"invalid offline helper name: {helper_name!r}")
    return helper_name


def make_offline_helper_name() -> str:
    """Generate one dashboard-owned helper container name.

    The prefix names the owner; the random suffix keeps concurrent helpers
    apart. Discovery ignores the helper by its marker label, and ``--rm``
    removes it when the read finishes.
    """
    return f"agent-dashboard-offline-{secrets.token_hex(8)}"


def argv_inspect_offline(container_id: str) -> list[str]:
    """Argv for re-inspecting a stopped container before an Offline Read.

    The fresh ``docker inspect`` (spec section 12) decides liveness, yields
    the finish time that keys one read per stop, the image digest and the
    durable mounts. Besides the validated container ID the argv carries only
    the fixed subcommand.
    """
    validate_container_id(container_id)
    return ["docker", "inspect", container_id]


def argv_offline_status(
    image: str,
    mounts: Sequence[OfflineMount],
    exec_user: str,
    helper_name: str,
) -> list[str]:
    """Argv for one Offline Read ``status`` through a throwaway helper.

    The stopped image runs removed (``--rm``) with no network
    (``--network none``) as the instance's exec user, every volume
    re-mounted read-only at the same destination, and
    ``agentctl --contract 1 --offline status`` as the entrypoint command.
    The helper carries the dashboard-generated name plus the marker label
    discovery skips, so it is never mistaken for a managed instance. Every
    value is validated first (the image digest, each volume name and
    destination, the exec user, the helper name): a bad value raises
    :class:`ValueError` before any argv exists, and the read is reported as
    unavailable with that reason instead of running.
    """
    validate_offline_image(image)
    validate_exec_user(exec_user)
    validate_offline_helper_name(helper_name)
    if isinstance(mounts, (str, bytes)) or not isinstance(mounts, Sequence):
        raise ValueError(f"invalid offline mounts: {mounts!r}")
    checked = list(mounts)
    for mount in checked:
        if not isinstance(mount, OfflineMount):
            raise ValueError(f"invalid offline mount: {mount!r}")
        validate_offline_volume_name(mount.source)
        validate_offline_destination(mount.destination)
    argv = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--user",
        exec_user,
        "--name",
        helper_name,
        "--label",
        f"{OFFLINE_READ_MARKER_LABEL}=1",
        *[
            part
            for mount in checked
            for part in (
                "--mount",
                f"type=volume,src={mount.source},dst={mount.destination},readonly",
            )
        ],
        "--entrypoint",
        AGENTCTL_PATH,
        image,
        "--contract",
        str(CONTRACT_MAJOR),
        "--offline",
        "status",
    ]
    return argv


def _argv_offline(
    image: str,
    mounts: Sequence[OfflineMount],
    exec_user: str,
    helper_name: str,
    agentctl_argv: Sequence[str],
) -> list[str]:
    """Argv for one Offline Read through a throwaway helper.

    Shared builder behind the pinned ``argv_offline_*`` helpers: the
    stopped image runs removed with no network as the instance's exec
    user, every volume re-mounted read-only, and ``agentctl --contract 1
    --offline`` plus the validated agent call as the entrypoint command.
    """
    validate_offline_image(image)
    validate_exec_user(exec_user)
    validate_offline_helper_name(helper_name)
    if isinstance(mounts, (str, bytes)) or not isinstance(mounts, Sequence):
        raise ValueError(f"invalid offline mounts: {mounts!r}")
    checked = list(mounts)
    for mount in checked:
        if not isinstance(mount, OfflineMount):
            raise ValueError(f"invalid offline mount: {mount!r}")
        validate_offline_volume_name(mount.source)
        validate_offline_destination(mount.destination)
    if isinstance(agentctl_argv, (str, bytes)) or not isinstance(
        agentctl_argv, Sequence
    ):
        raise ValueError(f"invalid offline agentctl argv: {agentctl_argv!r}")
    parts = list(agentctl_argv)
    if not parts or any(not isinstance(part, str) or not part for part in parts):
        raise ValueError(f"invalid offline agentctl argv: {agentctl_argv!r}")
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--user",
        exec_user,
        "--name",
        helper_name,
        "--label",
        f"{OFFLINE_READ_MARKER_LABEL}=1",
        *[
            part
            for mount in checked
            for part in (
                "--mount",
                f"type=volume,src={mount.source},dst={mount.destination},readonly",
            )
        ],
        "--entrypoint",
        AGENTCTL_PATH,
        image,
        "--contract",
        str(CONTRACT_MAJOR),
        "--offline",
        *parts,
    ]


def argv_offline_attempts_list(
    image: str,
    mounts: Sequence[OfflineMount],
    exec_user: str,
    helper_name: str,
    limit: int = 100,
    before: str | None = None,
) -> list[str]:
    """Argv for one Offline Read ``attempts list`` page through a helper.

    The agent call is the pinned ``attempts list --limit 100 [--before
    <cursor>]`` shape (validated exactly like the online call); the helper
    runs it offline with no network and read-only volumes.
    """
    agentctl_argv = argv_contract_attempts_list(limit=limit, before=before)
    return _argv_offline(image, mounts, exec_user, helper_name, agentctl_argv)


def argv_offline_attempts_show(
    image: str,
    mounts: Sequence[OfflineMount],
    exec_user: str,
    helper_name: str,
    attempt_id: str,
) -> list[str]:
    """Argv for one Offline Read ``attempts show`` header through a helper.

    The agent call is the pinned ``attempts show <attempt-id>`` shape.
    """
    agentctl_argv = argv_contract_attempts_show(attempt_id)
    return _argv_offline(image, mounts, exec_user, helper_name, agentctl_argv)


def argv_offline_attempts_export(
    image: str,
    mounts: Sequence[OfflineMount],
    exec_user: str,
    helper_name: str,
    attempt_id: str,
    path: str,
) -> list[str]:
    """Argv for one Offline Read ``attempts export`` member through a helper.

    The agent call is the pinned ``attempts export <attempt-id> --path
    <path>`` shape.
    """
    agentctl_argv = argv_contract_attempts_export(attempt_id, path)
    return _argv_offline(image, mounts, exec_user, helper_name, agentctl_argv)


def argv_offline_cleanup(helper_name: str) -> list[str]:
    """Argv for the best-effort removal of a timed-out Offline Read helper.

    A ``docker run`` whose bound lapsed may still be starting (or stuck)
    under its helper name; the gateway removes it by the validated name so
    no helper outlives its read. Only the validated name varies.
    """
    validate_offline_helper_name(helper_name)
    return ["docker", "rm", "-f", helper_name]


def parse_inspect_offline(data: bytes) -> OfflineInspect:
    """Parse one ``docker inspect`` document into an Offline Read target.

    Yields the running state (unknown or missing reads as running, so the
    read is refused rather than risk the live engine's volume), the finish
    time that keys one read per stop (``""`` when the daemon reports none),
    the raw image digest, and the ``type=volume`` mounts. Bind mounts are
    never re-mounted into the helper and are skipped here, as are ephemeral
    mount types and entries missing their source or destination. Raises
    :class:`GatewayError` when the bytes are not a one-entry inspect array.
    """
    try:
        entries = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise GatewayError(f"docker inspect output is not JSON: {exc}") from exc
    if (
        not isinstance(entries, list)
        or not entries
        or not isinstance(entries[0], dict)
    ):
        raise GatewayError("docker inspect output is not an array")
    entry = entries[0]
    state = entry.get("State")
    if not isinstance(state, dict):
        running = True
    elif state.get("Running") is True or state.get("Paused") is True:
        running = True
    else:
        status = state.get("Status")
        if isinstance(status, str) and status:
            running = status not in OFFLINE_STOPPED_STATUSES
        else:
            running = state.get("Running") is not False
    finished = state.get("FinishedAt") if isinstance(state, dict) else None
    finished_at = finished if isinstance(finished, str) else ""
    image = entry.get("Image")
    raw_mounts = entry.get("Mounts")
    mounts: list[OfflineMount] = []
    if isinstance(raw_mounts, list):
        for item in raw_mounts:
            if not isinstance(item, dict):
                continue
            if str(item.get("Type", "")).lower() != "volume":
                continue
            name = item.get("Name")
            source = (
                name
                if isinstance(name, str) and name
                else item.get("Source")
            )
            destination = item.get("Destination")
            if not isinstance(source, str) or not source:
                continue
            if not isinstance(destination, str) or not destination:
                continue
            mounts.append(OfflineMount(source, destination))
    return OfflineInspect(
        running=running,
        finished_at=finished_at,
        image=image if isinstance(image, str) else "",
        mounts=tuple(mounts),
    )


@dataclass(frozen=True)
class FileResult:
    """One Evidence file read: ``content`` (up to the cap), its header size,
    and whether the preview was truncated."""

    content: bytes
    total_size: int
    truncated: bool


async def _spawn_docker_cli(argv: list[str]):
    """Spawn the Docker CLI; raise when it cannot even start."""
    try:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise DockerNotAvailableError(
            "docker CLI not found: install Docker and ensure it is on PATH"
        ) from exc
    except OSError as exc:
        raise DockerNotAvailableError(f"cannot run docker CLI: {exc}") from exc


async def _kill_and_reap(proc) -> None:
    """Kill a still-running Docker CLI child and reap it.

    A child that already exited (``returncode`` set, so the transport has
    reaped it) is left alone; a child that disappears mid-cleanup is quiet
    too, so a cancellation or error path never raises a second error.
    Always awaited before the original error propagates, so an orphaned
    ``docker`` child can never keep a container locked in dockerd.
    """
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except ProcessLookupError:
            pass


async def _bounded_wait(proc, coro, timeout: float, error_cls, message: str):
    """Await a ``proc`` read bounded by ``timeout`` seconds, then return it.

    On the gateway's own timeout the child is killed and reaped (exactly as
    before), then the typed error raises. On cancellation or any other error
    a still-running child is likewise killed and reaped before the original
    error propagates (a ``CancelledError`` stays a ``CancelledError``, never
    a gateway error), so no exit path leaks a running ``docker`` child.
    """
    try:
        return await asyncio.wait_for(coro, timeout)
    except TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise error_cls(message) from exc
    except BaseException:
        await _kill_and_reap(proc)
        raise


class _NeedMoreTar(Exception):
    """Internal: fewer than one tar header block read so far."""


def _first_member_offset(data: bytes) -> tuple[int, int, str]:
    """``(size, content offset, typeflag)`` of the tar stream's first member.

    A byte-level header walk (pax extended headers are skipped) that tells
    the streaming read exactly where the content starts, so at most the cap
    is read before the ``docker cp`` process is killed. Raises
    :class:`_NeedMoreTar` when fewer than one header block is available and
    :class:`GatewayError` (``layout not recognised``) when the bytes are not
    a tar stream or hold no file member.
    """
    pos = 0
    while True:
        if len(data) < pos + _TAR_BLOCK:
            raise _NeedMoreTar()
        header = data[pos : pos + _TAR_BLOCK]
        if header == _ZERO_BLOCK:
            raise GatewayError(
                "layout not recognised: evidence archive holds no file"
            )
        try:
            size = int(header[124:136].rstrip(b"\0 ").strip() or b"0", 8)
        except ValueError as exc:
            raise GatewayError(
                "layout not recognised: evidence archive is not a tar stream"
            ) from exc
        if size < 0:
            raise GatewayError(
                "layout not recognised: evidence archive is not a tar stream"
            )
        typeflag = chr(header[156])
        if typeflag in ("x", "X", "g"):
            pos += _TAR_BLOCK + -(-size // _TAR_BLOCK) * _TAR_BLOCK
            continue
        return size, pos + _TAR_BLOCK, typeflag


def _tar_first_member(data: bytes) -> tarfile.TarInfo | None:
    """The tar stream's first member, parsed with ``tarfile`` streaming mode.

    Returns ``None`` when the stream holds no member at all; raises
    :class:`GatewayError` (``layout not recognised``) on anything else that
    is not exactly one leading regular-file member's header.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r|") as tar:
            return tar.next()
    except GatewayError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        raise GatewayError(
            "layout not recognised: evidence archive is not a tar stream"
        ) from exc


def _extract_single_member(data: bytes) -> bytes:
    """The content of a tar stream holding exactly one regular-file member.

    Anything else (no member, a directory or symlink member, several
    members) is ``layout not recognised``.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r|") as tar:
            first = tar.next()
            if first is None:
                raise GatewayError(
                    "layout not recognised: evidence archive holds no file"
                )
            if not first.isfile():
                raise GatewayError(
                    "layout not recognised: evidence archive holds no regular file"
                )
            extracted = tar.extractfile(first)
            content = extracted.read() if extracted is not None else b""
            if tar.next() is not None:
                raise GatewayError(
                    "layout not recognised: evidence archive holds several files"
                )
            return content
    except GatewayError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        raise GatewayError(
            "layout not recognised: evidence archive is not a tar stream"
        ) from exc


class ProcessRunner(Protocol):
    """Runs one Docker argv to a finished exec: the injectable seam for tests.

    The default runner is the existing async subprocess path, with its
    timeouts and kill-and-reap. Tests inject a replaying runner at this
    boundary instead of touching Docker.
    """

    async def run(
        self, argv: list[str], *, timeout: float, timeout_error: GatewayError
    ) -> ControlExec:
        """Run ``argv`` to completion and report stdout, stderr and exit code.

        ``timeout`` bounds the run without progress: bytes on either stream
        restart the deadline. Raises ``timeout_error`` (after killing and
        reaping the child) when the run outlives ``timeout`` without
        progress, and :class:`DockerNotAvailableError` when Docker never
        started. Exit codes are reported, never raised.
        """
        ...  # pragma: no cover - the protocol is never run directly


class AsyncSubprocessRunner:
    """The default process runner: the existing async subprocess path."""

    async def run(
        self, argv: list[str], *, timeout: float, timeout_error: GatewayError
    ) -> ControlExec:
        """Spawn the Docker CLI and report its stdout, stderr and exit code.

        The bound is a progress bound: every stdout or stderr chunk restarts
        the deadline, so a slow producer that keeps streaming is never
        killed, while a stalled one trips the bound. A lapsed bound kills
        and reaps the child, then raises ``timeout_error``; a missing Docker
        CLI raises :class:`DockerNotAvailableError`. Anything else
        (including cancellation) reaps a still-running child before
        propagating.
        """
        proc = await _spawn_docker_cli(argv)
        out_stream = getattr(proc, "stdout", None)
        err_stream = getattr(proc, "stderr", None)
        can_stream = callable(getattr(out_stream, "read", None)) or callable(
            getattr(err_stream, "read", None)
        )
        if not can_stream and hasattr(proc, "communicate"):
            # Test doubles (and any proc without pipe streams) speak only
            # ``communicate``: bound the whole run, then kill and reap.
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout
                )
            except TimeoutError as exc:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except ProcessLookupError:
                    pass
                raise timeout_error from exc
            except BaseException:
                await _kill_and_reap(proc)
                raise
            return ControlExec(
                stdout=stdout,
                stderr=stderr,
                returncode=proc.returncode,
            )
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        async def _drain(stream: Any, chunks: list[bytes]) -> None:
            while True:
                data = await stream.read(65536)
                if not data:
                    return
                chunks.append(data)

        readers = []
        if out_stream is not None and callable(getattr(out_stream, "read", None)):
            readers.append(asyncio.create_task(_drain(out_stream, stdout_chunks)))
        if err_stream is not None and callable(getattr(err_stream, "read", None)):
            readers.append(asyncio.create_task(_drain(err_stream, stderr_chunks)))
        try:
            loop = asyncio.get_running_loop()
            seen = 0
            deadline = loop.time() + timeout
            pending = set(readers)
            while pending:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise timeout_error
                _done, pending = await asyncio.wait(pending, timeout=remaining)
                total = len(stdout_chunks) + len(stderr_chunks)
                if total != seen:
                    seen = total
                    deadline = loop.time() + timeout
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except TimeoutError as exc:
                raise timeout_error from exc
        except BaseException:
            for task in readers:
                task.cancel()
            await _kill_and_reap(proc)
            for task in readers:
                try:
                    await task
                except BaseException:
                    pass
            raise
        return ControlExec(
            stdout=b"".join(stdout_chunks),
            stderr=b"".join(stderr_chunks),
            returncode=proc.returncode,
        )


class DockerGateway:
    """Runs discovery and telemetry execs through the Docker CLI.

    ``timeout`` bounds discovery, telemetry, history and events execs;
    ``log_timeout`` bounds the Attempt log full-stream read, which moves
    more data. ``control_exec_timeout`` bounds the Control action and
    command-status execs, which wait on the agent's own socket, so it must
    stay greater than :data:`MIN_CONTROL_EXEC_TIMEOUT`. At most
    :data:`LOG_MAX_CONCURRENT` Attempt log reads run at once on
    ``_log_semaphore``, separate from the poll cycle's
    ``max_concurrent_execs``; control execs never take that semaphore.

    ``process_runner`` is the injectable seam every contract operation runs
    through; the default is the existing async subprocess path
    (:class:`AsyncSubprocessRunner`). The legacy path keeps its own inline
    spawn calls and is unchanged.
    """

    def __init__(
        self,
        timeout: float = 5.0,
        log_timeout: float = LOG_EXEC_TIMEOUT,
        control_exec_timeout: float = DEFAULT_CONTROL_EXEC_TIMEOUT,
        process_runner: ProcessRunner | None = None,
        contract_export_timeout: float | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError(f"timeout must be positive: {timeout}")
        if log_timeout <= 0:
            raise ValueError(f"log timeout must be positive: {log_timeout}")
        # ``not x > floor`` (not ``x <= floor``) so NaN is also a startup
        # error: every comparison with NaN is False, including ``<=``.
        if not control_exec_timeout > MIN_CONTROL_EXEC_TIMEOUT:
            raise ValueError(
                "control exec timeout must be greater than "
                f"{MIN_CONTROL_EXEC_TIMEOUT:g} s: {control_exec_timeout}"
            )
        if contract_export_timeout is not None and not contract_export_timeout > 0:
            raise ValueError(
                f"contract export timeout must be positive: {contract_export_timeout}"
            )
        self.timeout = timeout
        self.log_timeout = log_timeout
        self.control_exec_timeout = control_exec_timeout
        self.contract_export_timeout = contract_export_timeout
        self._log_semaphore = asyncio.Semaphore(LOG_MAX_CONCURRENT)
        self._control_in_flight: set[str] = set()
        self._offline_locks: dict[str, asyncio.Lock] = {}
        # One lock per container for Attempt Archive exports (issue #231):
        # at most one ``attempts export`` exec runs per container at a time,
        # so slow exports never pile up while a drawer stays open.
        self._export_locks: dict[str, asyncio.Lock] = {}
        self._process_runner = (
            process_runner if process_runner is not None else AsyncSubprocessRunner()
        )

    def offline_lock(self, container_id: str) -> asyncio.Lock:
        """One lock per stopped instance: at most one Offline Read runs at a time.

        Callers hold this across the inspect plus every helper run of one
        read (history paging holds it across pages; a torn export holds it
        across the retry), so two concurrent reads for the same container
        serialize while different containers never block each other. The
        gateway never acquires it itself: every Offline Read method runs
        lock-free and trusts its caller to hold it.
        """
        validate_container_id(container_id)
        existing = self._offline_locks.get(container_id)
        if existing is None:
            existing = asyncio.Lock()
            self._offline_locks[container_id] = existing
        return existing

    def export_lock(self, container_id: str) -> asyncio.Lock:
        """One lock per container for Attempt Archive exports (issue #231).

        Both export methods hold this across the exec, so at most one
        ``attempts export`` runs per container at a time; different
        containers never block each other. Gateway failures still
        propagate; the lock always releases.
        """
        validate_container_id(container_id)
        existing = self._export_locks.get(container_id)
        if existing is None:
            existing = asyncio.Lock()
            self._export_locks[container_id] = existing
        return existing

    def argv(self) -> list[list[str]]:
        return argv_list_instances()

    async def _run(self, argv: list[str]):
        """Spawn the Docker CLI; raise when it cannot even start."""
        return await _spawn_docker_cli(argv)

    async def list_instances(self) -> list[ManagedInstance]:
        """Run every discovery argv and merge rows by container ID.

        One ``docker ps -a`` call per label (see
        :func:`argv_list_instances`): a container carrying both labels
        comes back from both calls, so rows are merged by container ID
        before :func:`parse_ps_output` (which would otherwise mark the
        doubled address as duplicated). A merged row carrying the
        contract label keeps the contract path. All or nothing: any
        failing or timed-out call fails the whole discovery, never a
        partial fleet. One timeout (``self.timeout``) bounds the whole
        discovery, not each call separately.
        """
        argvs = self.argv()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        rows_by_id: dict[str, str] = {}
        contract_by_id: dict[str, bool] = {}
        for argv in argvs:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise DiscoveryTimeoutError(
                    f"docker ps timed out after {self.timeout:g} s"
                )
            proc = await self._run(argv)
            stdout, stderr = await _bounded_wait(
                proc,
                proc.communicate(),
                remaining,
                DiscoveryTimeoutError,
                f"docker ps timed out after {self.timeout:g} s",
            )
            if proc.returncode != 0:
                detail = stderr.decode(errors="replace").strip()
                if "permission denied" in detail.lower():
                    raise GatewayError(
                        f"permission denied running docker ps: {detail}"
                    )
                reason = detail or f"docker ps exited with status {proc.returncode}"
                raise GatewayError(reason)
            for line in stdout.decode(errors="replace").splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t")
                container_id = parts[0].strip() if parts else ""
                if not container_id:
                    continue
                has_contract = len(parts) == 9 and parts[4].strip() != ""
                if container_id not in rows_by_id:
                    rows_by_id[container_id] = line
                    contract_by_id[container_id] = has_contract
                elif has_contract and not contract_by_id[container_id]:
                    rows_by_id[container_id] = line
                    contract_by_id[container_id] = True
        return parse_ps_output("\n".join(rows_by_id.values()))

    async def telemetry(self, container_id: str) -> TelemetryExec:
        """Run one telemetry exec against a container ID (never a name).

        The exit code is reported, not raised: the collector classifies each
        exec into a poll outcome. Only a dashboard-side timeout raises
        (:class:`TelemetryTimeoutError`), after killing and reaping the
        client process.
        """
        proc = await self._run(argv_telemetry(container_id))
        stdout, _stderr = await _bounded_wait(
            proc,
            proc.communicate(),
            self.timeout,
            TelemetryTimeoutError,
            f"docker exec timed out after {self.timeout:g} s",
        )
        return TelemetryExec(stdout=stdout, returncode=proc.returncode)

    def control_in_flight(self, container_id: str) -> bool:
        """True while a control or command-status exec for this container runs.

        The collector checks this right before a telemetry exec (after taking
        the poll semaphore) and skips that instance's poll while it holds.
        """
        return container_id in self._control_in_flight

    async def _run_control_exec(self, argv: list[str]) -> ControlExec:
        """Spawn one control argv and report its stdout, stderr and exit code.

        Exit codes are reported, not raised. A dashboard-side timeout kills
        and reaps the client process, then raises
        :class:`ControlTimeoutError`: killing the ``docker exec`` client does
        not stop ``agentctl`` inside the container, so a timeout means
        "outcome unknown".
        """
        return await self._process_runner.run(
            argv,
            timeout=self.control_exec_timeout,
            timeout_error=ControlTimeoutError(
                f"docker exec timed out after {self.control_exec_timeout:g} s"
            ),
        )

    async def contract_status(self, container_id: str, exec_user: str) -> ControlExec:
        """Run one contract ``status`` poll against a container ID (never a name).

        Exactly ``docker exec --user <exec-user> <container-id>
        /usr/local/bin/agentctl --contract 1 status``: no TTY flag, no
        stdin. The bound is the contract's read policy for ``status``
        (10 s). The exit code is reported, never raised: the collector
        classifies each exec into a poll outcome. A bad container ID or
        exec user raises :class:`ValueError` before anything is spawned.
        """
        return await self.contract_exec(
            container_id, ["status"], exec_user=exec_user, operation="status"
        )

    async def contract_exec(
        self,
        container_id: str,
        agentctl_argv: Sequence[str],
        *,
        exec_user: str = AGENT_USER,
        operation: str = "mutation",
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one contract ``agentctl`` exec through the injectable runner.

        The argv is built here from validated values (contract section 3.1);
        exit codes are reported, never raised. The bound comes from the
        contract's timeout policy (spec section 3.3) for ``operation`` unless
        ``timeout`` overrides it with a positive number of seconds. Raises
        :class:`DockerNotAvailableError` when Docker never started and
        :class:`ControlTimeoutError` (after killing and reaping the client)
        when the bound lapses: killing the ``docker exec`` client does not
        stop ``agentctl`` inside the container, so a timeout means "outcome
        unknown" and the same request ID may be retried.
        """
        argv = argv_contract_exec(container_id, agentctl_argv, exec_user=exec_user)
        # ``not x > 0`` (not ``x <= 0``) so NaN is also a startup error:
        # every comparison with NaN is False, including ``<=``.
        if timeout is not None and not timeout > 0:
            raise ValueError(f"contract exec timeout must be positive: {timeout}")
        effective = contract_client.timeout_for(operation, timeout)
        return await self._process_runner.run(
            argv,
            timeout=effective,
            timeout_error=ControlTimeoutError(
                f"docker exec timed out after {effective:g} s"
            ),
        )

    async def inspect_offline(self, container_id: str) -> OfflineInspect:
        """Re-inspect one stopped container for an Offline Read (never a start).

        Runs the pinned ``docker inspect`` argv and parses the running
        state, the finish time, the image digest and the ``type=volume``
        mounts (spec section 12). A bad container ID or an unparsable
        document raises :class:`ValueError`/:class:`GatewayError` before
        anything runs; a nonzero exit or a lapsed bound raises
        :class:`GatewayError` (the read is retried next cycle).
        """
        proc = await self._run(argv_inspect_offline(container_id))
        stdout, stderr = await _bounded_wait(
            proc,
            proc.communicate(),
            self.timeout,
            TelemetryTimeoutError,
            f"docker inspect timed out after {self.timeout:g} s",
        )
        if proc.returncode != 0:
            detail = stderr.decode(errors="replace").strip()
            reason = detail or f"docker inspect exited with status {proc.returncode}"
            raise GatewayError(reason)
        return parse_inspect_offline(stdout)

    async def offline_status(
        self,
        image: str,
        mounts: Sequence[OfflineMount],
        exec_user: str,
        *,
        helper_name: str | None = None,
    ) -> ControlExec:
        """Run one Offline Read ``status`` through a throwaway helper container.

        The stopped image runs removed with no network, every volume
        re-mounted read-only and the instance's exec user (see
        :func:`argv_offline_status`). The bound is the contract's read
        policy for ``status`` (10 s). Exit codes are reported, never raised:
        the collector classifies each exec into a poll outcome. A bad value
        raises :class:`ValueError` before anything is spawned (the read is
        reported as unavailable with that reason). On a lapsed bound the
        helper is removed best-effort (``docker rm -f``) and
        :class:`ControlTimeoutError` raises: killing the ``docker run``
        client does not stop the helper, so the removal keeps no helper
        past its read.
        """
        name = (
            make_offline_helper_name()
            if helper_name is None
            else validate_offline_helper_name(helper_name)
        )
        argv = argv_offline_status(image, mounts, exec_user, name)
        effective = contract_client.timeout_for("status")
        try:
            return await self._process_runner.run(
                argv,
                timeout=effective,
                timeout_error=ControlTimeoutError(
                    f"docker run timed out after {effective:g} s"
                ),
            )
        except ControlTimeoutError:
            cleanup = argv_offline_cleanup(name)
            try:
                await self._process_runner.run(
                    cleanup,
                    timeout=OFFLINE_CLEANUP_TIMEOUT,
                    timeout_error=ControlTimeoutError(
                        "docker rm timed out "
                        f"after {OFFLINE_CLEANUP_TIMEOUT:g} s"
                    ),
                )
            except Exception:
                pass
            raise

    async def _run_offline(
        self,
        image: str,
        mounts: Sequence[OfflineMount],
        exec_user: str,
        agentctl_argv: Sequence[str],
        operation: str,
        *,
        helper_name: str | None = None,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one Offline Read helper for an arbitrary agent call.

        The argv is the pinned offline ``docker run`` shape (see
        :func:`_argv_offline`); the bound is the contract's timeout policy
        for ``operation``. Exit codes are reported, never raised. A bad
        value raises :class:`ValueError` before anything is spawned. On a
        lapsed bound the helper is removed best-effort and
        :class:`ControlTimeoutError` raises. Callers hold
        :meth:`offline_lock` across the read; this method never acquires it.
        """
        name = (
            make_offline_helper_name()
            if helper_name is None
            else validate_offline_helper_name(helper_name)
        )
        argv = _argv_offline(image, mounts, exec_user, name, agentctl_argv)
        effective = contract_client.timeout_for(operation, timeout)
        try:
            return await self._process_runner.run(
                argv,
                timeout=effective,
                timeout_error=ControlTimeoutError(
                    f"docker run timed out after {effective:g} s"
                ),
            )
        except ControlTimeoutError:
            cleanup = argv_offline_cleanup(name)
            try:
                await self._process_runner.run(
                    cleanup,
                    timeout=OFFLINE_CLEANUP_TIMEOUT,
                    timeout_error=ControlTimeoutError(
                        "docker rm timed out "
                        f"after {OFFLINE_CLEANUP_TIMEOUT:g} s"
                    ),
                )
            except Exception:
                pass
            raise

    async def offline_attempts_list(
        self,
        image: str,
        mounts: Sequence[OfflineMount],
        exec_user: str,
        *,
        limit: int = 100,
        before: str | None = None,
        helper_name: str | None = None,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one Offline Read ``attempts list`` page through a helper.

        The agent call is the pinned ``attempts list --limit 100 [--before
        <cursor>]`` shape run offline (same view models as the online
        read); the bound is the contract's ``attempts-list`` policy (15 s).
        """
        agentctl_argv = argv_contract_attempts_list(limit=limit, before=before)
        return await self._run_offline(
            image,
            mounts,
            exec_user,
            agentctl_argv,
            "attempts-list",
            helper_name=helper_name,
            timeout=timeout,
        )

    async def offline_attempt_show(
        self,
        image: str,
        mounts: Sequence[OfflineMount],
        exec_user: str,
        attempt_id: str,
        *,
        helper_name: str | None = None,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one Offline Read ``attempts show`` header through a helper.

        The agent call is the pinned ``attempts show <attempt-id>`` shape
        run offline; the bound is the contract's ``attempts-show`` policy
        (15 s).
        """
        agentctl_argv = argv_contract_attempts_show(attempt_id)
        return await self._run_offline(
            image,
            mounts,
            exec_user,
            agentctl_argv,
            "attempts-show",
            helper_name=helper_name,
            timeout=timeout,
        )

    async def offline_attempt_export(
        self,
        image: str,
        mounts: Sequence[OfflineMount],
        exec_user: str,
        attempt_id: str,
        path: str,
        *,
        helper_name: str | None = None,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one Offline Read ``attempts export`` member through a helper.

        The agent call is the pinned ``attempts export <attempt-id> --path
        <path>`` shape run offline; the bound is the contract's
        ``attempts-export`` progress policy (30 s).
        """
        agentctl_argv = argv_contract_attempts_export(attempt_id, path)
        return await self._run_offline(
            image,
            mounts,
            exec_user,
            agentctl_argv,
            "attempts-export",
            helper_name=helper_name,
            timeout=timeout,
        )

    async def contract_attempts_list(
        self,
        container_id: str,
        exec_user: str,
        *,
        limit: int = 100,
        before: str | None = None,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one ``attempts list --limit 100 [--before <cursor>]`` page.

        The argv is pinned here from validated values (contract section 3.1,
        no TTY, no stdin); the bound is the contract's ``attempts-list``
        policy (15 s) unless ``timeout`` overrides it with a positive number
        of seconds. The exit code is reported, never raised: the contract
        history reader classifies each page into attempts or a clear
        message. A bad container ID, exec user, limit or cursor raises
        :class:`ValueError` before anything is spawned.
        """
        agentctl_argv = argv_contract_attempts_list(limit=limit, before=before)
        return await self.contract_exec(
            container_id,
            agentctl_argv,
            exec_user=exec_user,
            operation="attempts-list",
            timeout=timeout,
        )

    async def contract_attempt_show(
        self,
        container_id: str,
        exec_user: str,
        attempt_id: str,
        *,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one ``attempts show <attempt-id>`` header read.

        The argv is pinned here from validated values (contract section 3.1,
        no TTY, no stdin); the bound is the contract's ``attempts-show``
        policy (15 s) unless ``timeout`` overrides it with a positive number
        of seconds. The exit code is reported, never raised: the Attempt
        reader classifies each reply into a header or a clear message. A
        bad container ID, exec user or Attempt ID raises :class:`ValueError`
        before anything is spawned.
        """
        agentctl_argv = argv_contract_attempts_show(attempt_id)
        return await self.contract_exec(
            container_id,
            agentctl_argv,
            exec_user=exec_user,
            operation="attempts-show",
            timeout=timeout,
        )

    async def contract_attempt_export(
        self,
        container_id: str,
        exec_user: str,
        attempt_id: str,
        path: str,
        *,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one ``attempts export <attempt-id> --path <path>`` tar read.

        The argv is pinned here from validated values (contract section 3.1,
        no TTY, no stdin); the bound is the contract's ``attempts-export``
        progress policy (30 s without bytes) unless ``timeout`` overrides it
        with a positive number of seconds, falling back to the gateway's
        configured export timeout. A lapsed bound kills and reaps the
        client. The exit code is reported, never raised: the archive reader
        discards the output when a non-zero exit follows streaming output.
        A bad container ID, exec user, Attempt ID or path raises
        :class:`ValueError` before anything is spawned. Holds the
        per-container export lock (issue #231), so concurrent exports for
        one container serialize instead of piling up inside it.
        """
        agentctl_argv = argv_contract_attempts_export(attempt_id, path)
        override = timeout if timeout is not None else self.contract_export_timeout
        async with self.export_lock(container_id):
            return await self.contract_exec(
                container_id,
                agentctl_argv,
                exec_user=exec_user,
                operation="attempts-export",
                timeout=override,
            )

    async def contract_attempt_export_members(
        self,
        container_id: str,
        exec_user: str,
        attempt_id: str,
        paths: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> ControlExec:
        """Run one ``attempts export <attempt-id> --path <p>...`` tar read.

        Like :meth:`contract_attempt_export` (same bound, same reporting),
        for up to :data:`MAX_EXPORT_MEMBERS` members in one exec. A bad
        container ID, exec user, Attempt ID or path list raises
        :class:`ValueError` before anything is spawned. Holds the
        per-container export lock (issue #231), like the single-member
        read, so concurrent exports for one container serialize.
        """
        agentctl_argv = argv_contract_attempts_export_members(attempt_id, paths)
        override = timeout if timeout is not None else self.contract_export_timeout
        async with self.export_lock(container_id):
            return await self.contract_exec(
                container_id,
                agentctl_argv,
                exec_user=exec_user,
                operation="attempts-export",
                timeout=override,
            )

    def _claim_control(self, container_id: str) -> None:
        """Take the per-container control slot, or raise :class:`ControlBusyError`.

        The check and the claim run with no await between them, so two
        concurrent calls for one container cannot both win. Different
        containers never block each other, and the slot never touches the
        poll cycle's ``max_concurrent_execs`` semaphore.
        """
        if container_id in self._control_in_flight:
            raise ControlBusyError(
                f"another control exec for container {container_id} is already in flight"
            )
        self._control_in_flight.add(container_id)

    async def _run_single_control(self, container_id: str, argv: list[str]) -> ControlExec:
        """Run one validated control argv in the per-container slot.

        Claims the slot (raising :class:`ControlBusyError` when another
        control exec for the same container is in flight, before anything is
        spawned), runs the exec, and always releases the slot.
        """
        self._claim_control(container_id)
        try:
            return await self._run_control_exec(argv)
        finally:
            self._control_in_flight.discard(container_id)

    async def control(
        self,
        container_id: str,
        action: str,
        *,
        request_id: str,
        n: int | str | None = None,
        issue: int | str | None = None,
        expect_repo: str | None = None,
    ) -> ControlExec:
        """Run one Control action against a container ID (never a name).

        Exactly one ``agentctl`` command runs: there is no queue and no
        automatic retry. The argv is built inside the gateway from validated
        values, so a bad value raises :class:`ValueError` before any argv
        exists. The exit code is reported, not raised. Raises only
        :class:`DockerNotAvailableError` (nothing was sent),
        :class:`ControlTimeoutError` (after killing and reaping the client)
        and :class:`ControlBusyError` (another control exec for the same
        container ID is in flight).
        """
        argv = argv_control(
            container_id,
            action,
            request_id=request_id,
            n=n,
            issue=issue,
            expect_repo=expect_repo,
        )
        return await self._run_single_control(container_id, argv)

    async def command_status(self, container_id: str, request_id: str) -> ControlExec:
        """Run one read-only ``agentctl command <id>`` status exec.

        Shares the per-container control slot with :meth:`control`: a second
        call for the same container while one is in flight raises
        :class:`ControlBusyError` at once. Otherwise behaves like
        :meth:`control`: validated argv, reported exit codes, and only
        :class:`DockerNotAvailableError` or :class:`ControlTimeoutError`
        raised.
        """
        argv = argv_command_status(container_id, request_id)
        return await self._run_single_control(container_id, argv)

    async def _run_single_contract(
        self,
        container_id: str,
        agentctl_argv: Sequence[str],
        *,
        exec_user: str = AGENT_USER,
        operation: str = "mutation",
    ) -> ControlExec:
        """Run one validated contract argv in the per-container control slot.

        Claims the same slot as :meth:`control` (raising
        :class:`ControlBusyError` when another control exec for the same
        container is in flight), then runs through the injectable runner
        with the contract's timeout policy for ``operation``. Contract
        ``status`` polls never take this slot: they keep being polled
        while a Control action is in flight. Exit codes are reported,
        never raised.
        """
        self._claim_control(container_id)
        try:
            argv = argv_contract_exec(
                container_id, agentctl_argv, exec_user=exec_user
            )
            effective = contract_client.timeout_for(operation)
            return await self._process_runner.run(
                argv,
                timeout=effective,
                timeout_error=ControlTimeoutError(
                    f"docker exec timed out after {effective:g} s"
                ),
            )
        finally:
            self._control_in_flight.discard(container_id)

    async def contract_mutation(
        self,
        container_id: str,
        action: str,
        *,
        request_id: str,
        expect_repo: str,
        exec_user: str = AGENT_USER,
        n: int | str | None = None,
        issue: int | str | None = None,
    ) -> ControlExec:
        """Run one contract mutation in the control slot.

        The agentctl argv is pinned (``stop``/``resume``/``stop --after
        N``/``next issue I``/``handoff now``, each with space-separated
        ``--request-id`` and ``--expect-repo``); ``--expect-repo`` is always
        present and the legacy minimum-version table does not apply. Shares
        the per-container control slot with :meth:`control`: a second call
        for the same container raises :class:`ControlBusyError`. The bound
        is the contract's mutation policy (15 s). No automatic retry here:
        the caller retries ambiguous outcomes with the same request ID.
        """
        agentctl_argv = argv_contract_mutation(
            action, request_id, expect_repo, n=n, issue=issue
        )
        return await self._run_single_contract(
            container_id, agentctl_argv, exec_user=exec_user, operation=action
        )

    async def contract_command(
        self, container_id: str, request_id: str, *, exec_user: str = AGENT_USER
    ) -> ControlExec:
        """Run one read-only contract ``command <id>`` check in the slot.

        The agentctl argv is pinned (``["command", id]``). Shares the
        per-container control slot; the bound is the contract's read
        policy (10 s). Exit codes are reported, never raised.
        """
        agentctl_argv = argv_contract_command(request_id)
        return await self._run_single_contract(
            container_id, agentctl_argv, exec_user=exec_user, operation="command"
        )

    async def attempt_events(
        self, container_id: str, issue: int | str, started: str
    ) -> TelemetryExec:
        """Run one Attempt log events exec for a single attempt.

        Like :meth:`telemetry` the exit code is reported, not raised: the
        progress reader maps the stdout into limit readings. Only a
        dashboard-side timeout raises (:class:`TelemetryTimeoutError`),
        after killing and reaping the client process. An invalid container
        ID or attempt reference raises :class:`ValueError` before anything
        is spawned.
        """
        proc = await self._run(argv_attempt_events(container_id, issue, started))
        stdout, _stderr = await _bounded_wait(
            proc,
            proc.communicate(),
            self.timeout,
            TelemetryTimeoutError,
            f"docker exec timed out after {self.timeout:g} s",
        )
        return TelemetryExec(stdout=stdout, returncode=proc.returncode)

    async def attempt_history(self, container_id: str) -> TelemetryExec:
        """Run one Attempt log history exec against a container ID (never a name).

        Like :meth:`telemetry` the exit code is reported, not raised: the
        history reader maps the stdout into attempt summaries. Only a
        dashboard-side timeout raises (:class:`TelemetryTimeoutError`), after
        killing and reaping the client process. An invalid container ID
        raises :class:`ValueError` before anything is spawned.
        """
        proc = await self._run(argv_attempt_history(container_id))
        stdout, _stderr = await _bounded_wait(
            proc,
            proc.communicate(),
            self.timeout,
            TelemetryTimeoutError,
            f"docker exec timed out after {self.timeout:g} s",
        )
        return TelemetryExec(stdout=stdout, returncode=proc.returncode)

    async def attempt_log(
        self, container_id: str, issue: int | str, started: str
    ) -> TelemetryExec:
        """Run one Attempt log read for a single attempt's full event stream.

        Like :meth:`telemetry` the exit code is reported, not raised: the
        Attempt log reader maps the stdout into the header and the ordered
        event rows. The read is bounded by ``log_timeout`` (not ``timeout``)
        and at most :data:`LOG_MAX_CONCURRENT` such reads run at once on the
        log semaphore, separate from the poll cycle's ``max_concurrent_execs``.
        An invalid container ID or attempt reference raises
        :class:`ValueError` before anything is spawned.
        """
        argv = argv_attempt_log(container_id, issue, started)
        async with self._log_semaphore:
            proc = await self._run(argv)
            stdout, _stderr = await _bounded_wait(
                proc,
                proc.communicate(),
                self.log_timeout,
                AttemptLogTimeoutError,
                f"docker exec timed out after {self.log_timeout:g} s",
            )
            return TelemetryExec(stdout=stdout, returncode=proc.returncode)

    async def attempt_tail_log(
        self, container_id: str, issue: int | str, started: str
    ) -> TelemetryExec:
        """Run one Attempt log tail read for a single attempt's newest events.

        Like :meth:`attempt_log` the exit code is reported, not raised: the
        tail reader maps the stdout into the header and the newest ordered
        event rows with file line numbers (``seq``). The read is bounded by
        ``log_timeout`` (at most :data:`LOG_TAIL_CAP` parsed bytes plus a
        chunked line count) and shares the log semaphore with the other
        Attempt log reads. An invalid container ID or attempt reference raises
        :class:`ValueError` before anything is spawned.
        """
        argv = argv_attempt_tail_log(container_id, issue, started)
        async with self._log_semaphore:
            proc = await self._run(argv)
            stdout, _stderr = await _bounded_wait(
                proc,
                proc.communicate(),
                self.log_timeout,
                AttemptLogTimeoutError,
                f"docker exec timed out after {self.log_timeout:g} s",
            )
            return TelemetryExec(stdout=stdout, returncode=proc.returncode)

    async def list_run_files(
        self, container_id: str, issue: int | str, started: str
    ) -> list[str]:
        """List the file names in one attempt's run directory with ``ls -1``.

        Like :meth:`telemetry` the exit code is reported, not raised, except
        that a non-zero exit means the run is not there and maps to
        :class:`FileNotFoundError`. The read is bounded by ``log_timeout``
        and shares the log semaphore with the other Attempt log reads. An
        invalid container ID or attempt reference raises :class:`ValueError`
        before anything is spawned.
        """
        argv = argv_list_run_files(container_id, issue, started)
        number, dash_started = validate_attempt_ref(issue, started)
        async with self._log_semaphore:
            proc = await self._run(argv)
            stdout, _stderr = await _bounded_wait(
                proc,
                proc.communicate(),
                self.log_timeout,
                AttemptLogTimeoutError,
                f"docker exec timed out after {self.log_timeout:g} s",
            )
            if proc.returncode != 0:
                raise FileNotFoundError(
                    f"attempt not found: {number}/{dash_started}"
                )
            return [
                line
                for line in stdout.decode(errors="replace").splitlines()
                if line
            ]

    async def _cp_bytes(self, argv: list[str], what: str) -> bytes:
        """Drain one ``docker cp`` directory-tree copy into raw tar bytes.

        Unlike :meth:`read_file` (exactly one regular-file member, capped),
        a tree copy holds many members and is parsed by the caller, so the
        whole stream is returned. The read shares the log semaphore with the
        other Attempt log reads and is bounded by ``log_timeout``. A non-zero
        exit naming a missing path (a gone volume, or logs never written)
        maps to :class:`FileNotFoundError`; any other failure is a
        :class:`GatewayError`.
        """
        async with self._log_semaphore:
            proc = await self._run(argv)
            stdout, stderr = await _bounded_wait(
                proc,
                proc.communicate(),
                self.log_timeout,
                AttemptLogTimeoutError,
                f"docker cp timed out after {self.log_timeout:g} s",
            )
            if proc.returncode != 0:
                detail = stderr.decode(errors="replace").strip()
                lowered = detail.lower()
                if "could not find" in lowered or "no such" in lowered:
                    raise FileNotFoundError(f"{what} not found: {detail}")
                reason = detail or f"docker cp exited with status {proc.returncode}"
                raise GatewayError(reason)
            return stdout

    async def copy_logs(self, container_id: str) -> bytes:
        """Copy ``/data/logs`` out of a managed instance as raw tar bytes.

        The stopped-instance read path for the attempt list: ``docker cp``
        works on stopped containers where ``docker exec`` fails. The argv
        carries only the validated container ID plus the fixed source path
        (see :func:`argv_copy_logs`); member names are re-validated while
        parsing, never used in argv. A missing tree (a gone volume, or an
        instance that never wrote logs) maps to :class:`FileNotFoundError`.
        An invalid container ID raises :class:`ValueError` before anything
        is spawned.
        """
        return await self._cp_bytes(argv_copy_logs(container_id), "attempt logs")

    async def copy_run(
        self, container_id: str, issue: int | str, started: str
    ) -> bytes:
        """Copy one attempt's run directory out as raw tar bytes.

        The stopped-instance read path for a single attempt's header, event
        stream and file listing: ``docker cp`` works on stopped containers
        where ``docker exec`` fails. The argv carries only the validated
        container ID plus the validated attempt reference joined into the
        fixed source path (see :func:`argv_copy_run`). A missing run
        directory maps to :class:`FileNotFoundError`. An invalid container
        ID or attempt reference raises :class:`ValueError` before anything
        is spawned.
        """
        argv = argv_copy_run(container_id, issue, started)
        number, dash_started = validate_attempt_ref(issue, started)
        return await self._cp_bytes(argv, f"attempt {number}/{dash_started}")

    async def read_file(
        self,
        container_id: str,
        issue: int | str,
        started: str,
        filename: str,
        cap: int | None = EVIDENCE_PREVIEW_CAP,
    ) -> FileResult:
        """Read one Evidence file out of a managed instance with ``docker cp``.

        The argv carries the validated container ID plus the validated
        attempt reference and file name joined into the source path (never
        ``-L``, never a directory, no shell); the file name passes the
        allow-list here as well as in the route. ``docker cp`` streams a tar
        archive to stdout, parsed in streaming mode (``r|``): exactly one
        regular-file member is expected, anything else (a directory or
        symlink member, zero or several members, a non-tar stream) is
        ``layout not recognised``. The member header gives ``total_size``;
        at most ``cap`` content bytes are read before the ``docker cp``
        process is killed and reaped (``cap=None`` reads the whole file).
        The exit status of ``docker cp`` itself is honoured: a missing file
        is exit 1 with ``Could not find the file`` on stderr and maps to
        :class:`FileNotFoundError`. The read is bounded by ``log_timeout``
        and shares the log semaphore with the other Attempt log reads.
        """
        argv = argv_read_file(container_id, issue, started, filename)
        if cap is not None and (
            isinstance(cap, bool) or not isinstance(cap, int) or cap < 1
        ):
            raise ValueError(f"invalid cap: {cap!r}")
        async with self._log_semaphore:
            proc = await self._run(argv)
            return await _bounded_wait(
                proc,
                self._read_cp_result(proc, filename, cap),
                self.log_timeout,
                AttemptLogTimeoutError,
                f"docker cp timed out after {self.log_timeout:g} s",
            )

    async def _read_cp_result(
        self, proc, filename: str, cap: int | None
    ) -> FileResult:
        """Drain one ``docker cp`` tar stream into a capped :class:`FileResult`.

        Reads stdout chunk by chunk so a file over the cap stops the daemon
        side early (kill and reap); the tar membership decision itself always
        goes through ``tarfile`` in streaming mode. The byte-level header
        walk (:func:`_first_member_offset`) only tells the loop where the
        content starts, so at most the cap is read before the kill.
        """
        buf = bytearray()
        size: int | None = None
        offset = 0
        regular = False
        saw_non_regular = False
        while True:
            if (
                size is not None
                and regular
                and cap is not None
                and size > cap
                and len(buf) >= offset + cap
            ):
                break
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            if size is None and not saw_non_regular and len(buf) >= _TAR_BLOCK:
                try:
                    size, offset, typeflag = _first_member_offset(bytes(buf))
                except _NeedMoreTar:
                    pass
                except GatewayError:
                    pass  # Ruled precisely at EOF over the full stream.
                else:
                    regular = typeflag in ("0", "\0")
                    if not regular:
                        saw_non_regular = True
                        break
        data = bytes(buf)
        killed = bool(
            size is not None
            and regular
            and cap is not None
            and size > cap
            and len(data) >= offset + cap
        )
        if killed:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        else:
            # The loop left early only for a non-regular first member; drain
            # the rest so stderr can be read without deadlocking the pipes.
            while await proc.stdout.read(65536):
                pass
        stderr = await proc.stderr.read()
        returncode = await proc.wait()
        if returncode != 0 and b"could not find the file" in stderr.lower():
            raise FileNotFoundError(f"evidence file not found: {filename!r}")
        if killed:
            # The preview stops at the cap, so a trailing second member
            # cannot be checked; the buffered head always holds the full
            # header blocks, which tarfile confirms as one regular file.
            # This is deliberate: the spec's kill-after-cap rule takes
            # precedence over its exactly-one-member rule on the truncated
            # path, because confirming a trailer would mean reading past
            # the cap. Full (unkilled) reads still enforce exactly one.
            first = _tar_first_member(data)
            if first is None or not first.isfile():
                raise GatewayError(
                    "layout not recognised: "
                    "evidence archive holds no regular file"
                )
            content = data[offset : offset + (cap if cap is not None else 0)]
            total = first.size
        elif saw_non_regular:
            raise GatewayError(
                "layout not recognised: "
                "evidence archive holds no regular file"
            )
        else:
            content = _extract_single_member(data)
            total = size if size is not None else len(content)
        return FileResult(
            content=content,
            total_size=total,
            truncated=total > len(content),
        )
