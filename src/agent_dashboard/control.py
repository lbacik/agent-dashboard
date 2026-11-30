"""Control console availability: the dashboard control mode plus per-action rules.

Pure view-model functions (spec sections 2, 5.1, 5.2) for the Control
console. Templates receive only these results; there is no public
JSON API. A missing field leaves the action enabled: the agent is the
authority, and its rejection is harmless and shown with its reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .config import is_loopback

#: Composer labels in the same order.
ACTION_LABELS = {
    "stop": "Stop",
    "stop_after": "Stop after N",
    "resume": "Resume",
    "handoff": "Handoff now",
    "next_issue": "Next issue",
}

#: Exact ``agentctl`` preview per action (``{n}`` / ``{issue}`` filled live).
ACTION_COMMANDS = {
    "stop": "stop",
    "stop_after": "stop --after {n}",
    "resume": "resume",
    "handoff": "handoff now",
    "next_issue": "next issue {issue}",
}

#: Card titles per terminal acknowledgement (spec section 8.4).
TERMINAL_TITLES = {
    "completed": "Completed",
    "superseded": "Superseded",
    "not fulfilled": "Not fulfilled",
}

#: Card tones per terminal acknowledgement (spec section 8.4): Completed
#: ok, Superseded muted, Not fulfilled warn. Every card also has a text
#: title, so its state never relies on colour alone.
TERMINAL_TONES = {
    "completed": "ok",
    "superseded": "muted",
    "not fulfilled": "warn",
}

#: Body when the tracked container is gone or was recreated (spec 8.4).
GONE_BODY = (
    "Instance replaced or unavailable; the agent's record of this command "
    "is on its /data volume."
)

#: Body when the command fell out of the last 10 recorded commands.
EVICTED_BODY = "No longer in the last 10 commands"

#: Body while the command is not yet in the latest good snapshot.
WAITING_BODY = "waiting for the next snapshot"

#: "Controls unavailable" reasons for a non-live Reach (spec section 5.1).
REACH_REASONS = {
    "stale": "the snapshot is stale (newer polls failed)",
    "unreachable": "the agent is unreachable",
    "not running": "the container is not running",
    "unsupported": "this agent's telemetry is not supported",
}


#: "Controls unavailable" reason for a LAN viewer (spec section 7.1): the
#: Role decides per request whether an Operator may issue Control actions.
VIEWER_REASON = "your account can view but not issue Control actions"


@dataclass(frozen=True)
class ControlMode:
    """Dashboard-wide Control availability, computed once at startup.

    ``unauthenticated`` is true when Control actions are available on a
    non-loopback bind without sign-in (ADR 0015).
    """

    available: bool = True
    reason: str | None = None
    unauthenticated: bool = False


def compute_control_mode(
    *,
    control_enabled: bool = True,
    host: str = "127.0.0.1",
    lan_mode: bool = False,
    unauthenticated_control: bool = False,
) -> ControlMode:
    """First matching unavailable reason (spec section 2.4), else available.

    Outside LAN mode a non-loopback bind is read-only unless
    ``unauthenticated_control`` is on (ADR 0015); in LAN mode the bind is
    never a reason. ``host_check`` no longer enters this function (ADR 0010
    migration).
    """
    if not control_enabled:
        return ControlMode(
            available=False,
            reason="control is off (AGENT_DASHBOARD_CONTROL=off, read-only mode)",
        )
    if not lan_mode and not is_loopback(host or ""):
        if unauthenticated_control:
            return ControlMode(available=True, reason=None, unauthenticated=True)
        return ControlMode(
            available=False,
            reason=(
                f"the dashboard is bound to a non-loopback address ({host}); "
                "Control actions beyond loopback need LAN mode "
                "(AGENT_DASHBOARD_LAN_MODE=on), or Control without sign-in "
                "(AGENT_DASHBOARD_UNAUTHENTICATED_CONTROL=on)"
            ),
        )
    return ControlMode(available=True, reason=None)


def request_control_mode(
    mode: ControlMode,
    *,
    role: str | None = None,
    lan_mode: bool = False,
) -> ControlMode:
    """Per-request Control availability (spec section 7.1).

    The startup dashboard control mode first, then, in LAN mode, the
    Operator's Role: ``viewer`` gives "your account can view but not issue
    Control actions". The same function feeds the "Controls unavailable"
    line and every Control POST route; the top bar's Control chip keeps
    showing the startup dashboard mode, not the Role.
    """
    if not mode.available:
        return mode
    if lan_mode and role == "viewer":
        return ControlMode(available=False, reason=VIEWER_REASON)
    return mode


@dataclass(frozen=True)
class ControlAction:
    """One Control action: enabled with an optional note, or disabled with its reason."""

    key: str
    label: str
    enabled: bool
    reason: str | None = None
    note: str | None = None
    checked: bool = False
    command: str = ""


@dataclass(frozen=True)
class ControlAvailability:
    """The console body: an unavailable reason, or the per-action composer."""

    unavailable: str | None = None
    actions: tuple[ControlAction, ...] = ()
    stale_note: str | None = None

    @property
    def any_enabled(self) -> bool:
        return any(a.enabled for a in self.actions)


def control_slug(name: str) -> str:
    """Stable per-instance slug for cockpit element IDs.

    Percent-encoding (rather than lossy punctuation folding) keeps the
    slug injective: two instances whose names punctuate identically still
    get distinct summary/bar IDs, so an out-of-band swap never lands on
    another instance's module.
    """
    return quote(name, safe="")


#: Control actions the dashboard offers on live contract instances, in
#: composer order (spec "Control actions (contract path)"): the two core
#: mutations plus the capability-gated ones. Recovery (``recovery_retry``,
#: ``recovery_release``) and ``errors_reset`` are never offered.
CONTRACT_ACTION_ORDER = ("stop", "stop_after", "resume", "handoff", "next_issue")

#: Exact ``agentctl`` preview per contract action (``N`` / ``<n>`` filled live).
CONTRACT_ACTION_COMMANDS = {
    "stop": "stop",
    "stop_after": "stop --after N",
    "resume": "resume",
    "handoff": "handoff now",
    "next_issue": "next issue <n>",
}

#: The Operator Capability each gated contract action needs in
#: ``identity.capabilities``; core actions (``stop``, ``resume``) need none.
CONTRACT_CAPABILITY_FOR_ACTION = {
    "stop_after": "stop-after",
    "next_issue": "next-issue",
    "handoff": "operator-handoff",
}


def contract_availability(
    *,
    reach: str,
    mode: ControlMode | None = None,
    capabilities: Any = None,
) -> ControlAvailability:
    """Build the console view model for one live contract instance.

    The dashboard-wide control mode and request protection still apply;
    Reach gates the composer like the legacy path. On a live instance the
    two core mutations are always offered, and each gated action only when
    the latest good snapshot advertises its capability in
    ``identity.capabilities``: ``stop-after`` offers ``stop --after``,
    ``next-issue`` offers ``next issue`` and ``operator-handoff`` offers
    ``handoff now``. Unadvertised actions are hidden, never inferred from
    the backend name or image. The target binding (container ID plus Target
    Repository, ADR 0006) is checked server-side at submit time, and the
    agent remains the authority for anything the snapshot does not say.
    """
    active_mode = mode if mode is not None else ControlMode(available=True)
    if not active_mode.available:
        return ControlAvailability(unavailable=active_mode.reason or "unavailable")
    if reach != "live":
        return ControlAvailability(
            unavailable=REACH_REASONS.get(reach, f"the snapshot is {reach}")
        )
    if isinstance(capabilities, str):
        advertised: set[str] = set()
    elif isinstance(capabilities, (list, tuple, set, frozenset)):
        advertised = {cap for cap in capabilities if isinstance(cap, str)}
    else:
        advertised = set()
    actions = tuple(
        ControlAction(
            key=key,
            label=ACTION_LABELS[key],
            enabled=True,
            reason=None,
            note=None,
            checked=key == "stop",
            command=CONTRACT_ACTION_COMMANDS[key],
        )
        for key in CONTRACT_ACTION_ORDER
        if CONTRACT_CAPABILITY_FOR_ACTION.get(key) is None
        or CONTRACT_CAPABILITY_FOR_ACTION[key] in advertised
    )
    return ControlAvailability(unavailable=None, actions=actions)








@dataclass(frozen=True)
class FollowResult:
    """Where one tracked command stands (spec section 8.4 "Following").

    ``outcome`` is ``following`` (an accepted card that keeps tracking),
    ``terminal`` (completed, superseded or not fulfilled: tracking stops),
    ``paused`` (Reach is not live: the message names the reach reason and
    the card keeps following), ``waiting`` (the ID is not in the latest
    good snapshot yet: the card keeps following), ``evicted`` (the ID
    fell out of the last 10: the card stops and offers Check status) or
    ``gone`` (the container was replaced or the instance is gone: the
    card stops). ``following`` mirrors whether the card keeps its
    ``sse:fleet`` track trigger; ``check_status`` whether it offers the
    Check status button.
    """

    outcome: str
    acknowledgement: str | None = None
    title: str = "Accepted"
    tone: str = "info"
    body: str = ""
    progress: str | None = None
    following: bool = False
    check_status: bool = False




__all__ = [
    "ACTION_COMMANDS",
    "ACTION_LABELS",
    "EVICTED_BODY",
    "GONE_BODY",
    "VIEWER_REASON",
    "REACH_REASONS",
    "TERMINAL_TITLES",
    "TERMINAL_TONES",
    "WAITING_BODY",
    "ControlAction",
    "ControlAvailability",
    "ControlMode",
    "FollowResult",
    "compute_control_mode",
    "contract_availability",
    "control_slug",
    "request_control_mode",
]
