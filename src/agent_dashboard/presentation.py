"""Reach, status headline, attention rank and age formatting.

Reach is how current the dashboard's view of a managed instance is; the
status headline is the one sentence derived from the reach and the latest
contract snapshot; the attention rank orders rows so the instances needing
the operator first come first. A ``schema_version`` higher than this
dashboard reads keeps only the stable fields, so the instance renders as
unsupported rather than live.
"""

from __future__ import annotations

from .collector import (
    AGENT_UNREACHABLE,
    CONTRACT_MISMATCH,
    GOOD,
    NOT_SUPPORTED,
    NOT_SUPPORTED_REASON,
    SNAPSHOT_FAILED,
    TIMEOUT,
    UNSUPPORTED_OPERATION,
)

LIVE = "live"
STALE = "stale"
UNREACHABLE = "unreachable"
NOT_RUNNING = "not running"
UNSUPPORTED = "unsupported"

# Attention rank, lowest first: unreachable, recovery hold, consecutive
# errors and handoff in progress; then the soft threshold zone; then
# working, idle and offline.
RANK_UNREACHABLE = 0
RANK_RECOVERY = 1
RANK_ERRORS = 2
RANK_HANDOFF = 3
RANK_THRESHOLD = 4
RANK_WORKING = 5
RANK_IDLE = 6
RANK_OFFLINE = 7

# What each Attention rank means, for the rail's rank tag tooltip.
RANK_LABELS = {
    RANK_UNREACHABLE: "unreachable",
    RANK_RECOVERY: "recovery hold",
    RANK_ERRORS: "consecutive errors",
    RANK_HANDOFF: "handoff in progress",
    RANK_THRESHOLD: "near or past the soft threshold",
    RANK_WORKING: "working",
    RANK_IDLE: "idle",
    RANK_OFFLINE: "offline",
}

#: Rank reason for a contract row at the top tier because the snapshot
#: itself needs the operator (a current halt, or the last finished attempt
#: requiring attention), rather than because the instance is unreachable.
#: The numeric rank stays ``RANK_UNREACHABLE``; only the tooltip names the
#: reason. Legacy rows never carry a rank reason.
RANK_REASON_NEEDS_OPERATOR = "needs operator"


def derive_reach(container_state: str, outcome_kind: str | None) -> str:
    """Map container state plus the last poll outcome kind to a reach."""
    if container_state != "running":
        return NOT_RUNNING
    if outcome_kind == GOOD:
        return LIVE
    if outcome_kind in (AGENT_UNREACHABLE, TIMEOUT):
        return UNREACHABLE
    if outcome_kind in (UNSUPPORTED_OPERATION, NOT_SUPPORTED, CONTRACT_MISMATCH):
        return UNSUPPORTED
    if outcome_kind == SNAPSHOT_FAILED:
        return STALE
    # Never polled, or an outcome kind this version does not know: keep the
    # last good snapshot visible rather than crying wolf.
    return STALE


def format_age(seconds: float) -> str:
    """Format a snapshot age for the table: '12 s', '3 min', '2 h'."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h"


def build_headline(
    reach: str,
    *,
    reason: str,
    age_text: str | None,
    has_snapshot: bool,
) -> str:
    """One sentence saying what the instance is doing or needs."""
    if reach == LIVE:
        return "Live: reporting telemetry"
    if reach == UNREACHABLE:
        return f"Unreachable: {reason}"
    if reach == NOT_RUNNING:
        return "Not running"
    if reach == UNSUPPORTED:
        return NOT_SUPPORTED_REASON
    # Stale: the agent is up but the snapshot failed.
    if has_snapshot and age_text is not None:
        return f"Stale: last good snapshot {age_text} ago — {reason}"
    if reason:
        return f"Stale: {reason}"
    return "Waiting for the first telemetry poll"


def reach_for_snapshot(
    container_state: str, outcome_kind: str | None, snapshot: object | None = None
) -> str:
    """Reach for one instance from its container state and poll outcome.

    The snapshot argument is accepted for callers that pass the latest good
    snapshot through; it does not change the reach (a too-new contract
    schema renders as unsupported through the contract-mismatch outcome).
    """
    del snapshot
    return derive_reach(container_state, outcome_kind)


def attention_rank_title(rank: int, *, reason: str | None = None) -> str:
    """Tooltip text for a rank tag: the rank plus what it means.

    A contract row at the top tier because the snapshot needs the
    operator passes ``reason=RANK_REASON_NEEDS_OPERATOR`` so the tooltip
    names that reason instead of "unreachable"; every other caller leaves
    the reason unset and gets the plain rank label.
    """
    label = RANK_LABELS.get(rank, "unknown")
    if rank == RANK_UNREACHABLE and reason == RANK_REASON_NEEDS_OPERATOR:
        label = RANK_REASON_NEEDS_OPERATOR
    return f"Attention rank {rank}: {label} (lower needs the operator sooner)"
