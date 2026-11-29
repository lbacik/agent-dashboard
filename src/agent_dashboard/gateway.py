"""Docker gateway: the only module that builds Docker argv.

All Docker access uses argv lists (no shell). The gateway exposes discovery
(``list_instances``), one contract ``status`` exec per running container,
the contract ``attempts`` / ``export`` reads (live and via the Offline Read
helper for stopped containers), and one contract Control mutation or command
exec per live instance (at most one in flight per container). Exit codes are
never raised as errors here: the collector classifies each exec into a poll
outcome. Containers carrying only the legacy role label are discovered but
never polled, exec'd, copied or controlled (ADR 0018).
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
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

#: Container paths through discovery (ADR 0014, ADR 0018): the contract
#: ``agentctl --contract 1 status`` path is the only way in. A container
#: carrying only the legacy role label keeps this path value but carries an
#: unsupported note and is never polled.
CONTRACT_PATH = "contract"

#: Note for a container carrying only the legacy role label: it renders as
#: one unsupported Fleet row with no polling and no Control (ADR 0018).
UNSUPPORTED_NO_CONTRACT_LABEL = (
    "no contract label: add the agent-operator discovery labels "
    "(contract, instance, exec-user, backend)"
)

# Tab-separated columns: id, name, state, oneoff label value, then the
# contract discovery labels (contract presence, instance, exec user,
# backend) plus the Offline Read marker. A row whose contract column is
# non-empty takes the contract path; otherwise it is an unsupported row.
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


#: Legacy in-container collectors removed (ADR 0018): contract instances
#: are read with ``agentctl --contract 1`` and the ``/data/logs`` scripts,
#: layout markers, caps and attempt-reference shapes below are gone.

#: Default bound for one Control exec. Control execs wait on the agent's own
#: socket (up to 10 s), so the dashboard-side bound must stay above it;
#: anything smaller would turn every slow acceptance into "Outcome unknown".
DEFAULT_CONTROL_EXEC_TIMEOUT = 15.0

#: A control exec timeout at or below this is a startup error.
MIN_CONTROL_EXEC_TIMEOUT = 10.0


class GatewayError(Exception):
    """A Docker failure with a human-readable reason."""


class DockerNotAvailableError(GatewayError):
    pass


class DiscoveryTimeoutError(GatewayError):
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
    contract instance, else the container name. Every instance takes the
    contract path (ADR 0014, ADR 0018); the contract label wins when a
    container carries both. ``note`` explains why a row is never polled: a
    container without the contract label, a misconfigured contract
    container (bad instance name, missing or privileged exec user) or a
    duplicated address. ``duplicate`` is true when another container shares
    the address.
    """

    name: str
    container_id: str
    raw_state: str
    path: str = CONTRACT_PATH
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


def validate_container_id(container_id: str) -> str:
    """Return the container ID when it is a hex Docker ID, else raise.

    The gateway never addresses containers by name, so the argv carries only
    this validated value plus fixed constants: no shell, no raw paths.
    """
    if not isinstance(container_id, str) or not CONTAINER_ID_RE.fullmatch(container_id):
        raise ValueError(f"invalid container id: {container_id!r}")
    return container_id


#: Contract-path Control actions the dashboard offers on live contract
#: instances: the two core mutations plus the capability-gated ones (spec
#: "Control actions (contract path)"). ``stop_after`` needs the
#: ``stop-after`` capability, ``next_issue`` needs ``next-issue`` and
#: ``handoff`` needs ``operator-handoff``; unadvertised actions are hidden.
#: Recovery and errors-reset operations are never offered.
CONTRACT_CONTROL_ACTIONS = frozenset(
    {"stop", "stop_after", "resume", "handoff", "next_issue"}
)

#: ``stop --after`` takes 1-999 attempts, no leading zeros.
CONTRACT_N_RE = re.compile(r"[1-9][0-9]{0,2}\Z")
MAX_CONTRACT_N = 999

#: ``next issue`` takes an int32 issue number, no leading zeros.
CONTROL_ISSUE_RE = re.compile(r"[1-9][0-9]{0,9}\Z")
MAX_CONTROL_ISSUE = 2147483647

#: ``owner/name`` the confirmation form carried, passed to ``agentctl`` as
#: ``--expect-repo`` when the agent supports the guard.
EXPECT_REPO_RE = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}\Z")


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


def validate_contract_n(n: int | str) -> int:
    """Return the ``stop --after`` attempt count (1-999), else raise."""
    return _validate_control_int(
        n, CONTRACT_N_RE, MAX_CONTRACT_N, "attempts before stopping"
    )


def validate_control_issue(issue: int | str) -> int:
    """Return the ``next issue`` issue number (at most 2147483647), else raise."""
    return _validate_control_int(
        issue, CONTROL_ISSUE_RE, MAX_CONTROL_ISSUE, "issue number"
    )


def validate_expect_repo(expect_repo: str) -> str:
    """Return the expected ``owner/name`` repository, else raise.

    Anything else (empty, missing slash, whitespace, an extra ``=``/``--``
    flag shape) raises :class:`ValueError` before any argv exists.
    """
    if not isinstance(expect_repo, str) or EXPECT_REPO_RE.fullmatch(expect_repo) is None:
        raise ValueError(f"invalid expected repository: {expect_repo!r}")
    return expect_repo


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
    role label); every other row is an unsupported row that is never polled
    (ADR 0018). A contract row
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
                    name=name,
                    container_id=container_id,
                    raw_state=raw_state,
                    note=UNSUPPORTED_NO_CONTRACT_LABEL,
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
    """Runs discovery and contract execs through the Docker CLI.

    ``timeout`` bounds discovery and the offline re-inspect. Contract
    operations run through the injectable ``process_runner`` seam with the
    contract's own timeout policy (overridable per call); the default runner
    is the existing async subprocess path
    (:class:`AsyncSubprocessRunner`). ``control_exec_timeout`` bounds
    contract mutation execs, which wait on the agent's own socket, so it
    must stay greater than :data:`MIN_CONTROL_EXEC_TIMEOUT`.

    ``process_runner`` is the injectable seam every contract operation runs
    through; the default is the existing async subprocess path
    (:class:`AsyncSubprocessRunner`).
    """

    def __init__(
        self,
        timeout: float = 5.0,
        control_exec_timeout: float = DEFAULT_CONTROL_EXEC_TIMEOUT,
        process_runner: ProcessRunner | None = None,
        contract_export_timeout: float | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError(f"timeout must be positive: {timeout}")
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
        self.control_exec_timeout = control_exec_timeout
        self.contract_export_timeout = contract_export_timeout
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

    def control_in_flight(self, container_id: str) -> bool:
        """True while a contract mutation exec for this container runs.

        The collector checks this right before a contract ``status`` poll
        (after taking the poll semaphore) and skips that instance's poll
        while it holds.
        """
        return container_id in self._control_in_flight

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
            GatewayError,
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

    async def _run_single_contract(
        self,
        container_id: str,
        agentctl_argv: Sequence[str],
        *,
        exec_user: str = AGENT_USER,
        operation: str = "mutation",
    ) -> ControlExec:
        """Run one validated contract argv in the per-container control slot.

        Claims the control slot (raising :class:`ControlBusyError` when
        another control exec for the same container is in flight), then
        runs through the injectable runner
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
        present. Shares the per-container control slot: a second call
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
