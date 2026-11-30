"""Fleet overview: per-instance attempt outcomes over a range.

Aggregates every managed instance's contract attempt summaries for the fleet
page's lazily loaded overview panel (``/overview``). The panel takes the
instance drawer's range model (``range_stats``: presets plus a strip-picked
UTC date span), and both read through the shared contract history reader, so
the panel and the drawer card count the same attempts. Instances are read in
parallel, each bounded only by the gateway's own timeouts; an instance whose
attempt list cannot be read (gone volume, unreachable, layout not
recognised) keeps its reach and is excluded from the totals instead of
failing the aggregation.

Outcome groups follow the contract history reader (``outcome.label``,
display only); contract major 1 carries no per-attempt usage, so every
attempt counts as missing cost data, never zero. Instance order follows the
fleet's attention rank.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .charts import OUTCOME_SHAPES, LegendEntry
from .contract_history import (
    HISTORY_CAP_DEFAULT,
    OFFLINE_STARTED_MESSAGE,
    ContractAttempt,
    ContractHistoryResult,
    ContractStripDay,
    apply_contract_range,
    collect_contract_history,
    collect_contract_history_offline,
    contract_day_strip,
    contract_outcome_text,
    counts_by_label,
)
from .fleet import FleetRow
from .gateway import ControlTimeoutError, GatewayError
from .range_stats import RangeSpec

LOGS_GONE_MESSAGE = (
    "Attempt logs are unavailable for this instance: "
    "its volume is gone or it holds no logs."
)

NO_ATTEMPTS_YET = "No attempts recorded yet"
NO_ATTEMPTS_IN_WINDOW = "No attempts in this window"

#: The overview panel's cost figure: contract major 1 carries no per-attempt
#: usage, so attempts never read as zero cost.
NO_COST_DATA = "No cost data"


@dataclass(frozen=True)
class InstanceOverview:
    """One panel row: range-filtered outcome counts for one instance.

    ``counts`` maps outcome-label slugs (display only) to attempt counts
    over the range. Contract major 1 carries no per-attempt usage, so cost
    always reads as no cost data and ``cost_text`` names that (or the empty
    window) instead of zero.
    """

    name: str
    state: str
    container_id: str
    reach: str
    rank: int
    ok: bool
    error: str | None = None
    window: str = "all"
    total: int = 0
    shown: int = 0
    unreadable: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    outcome_text: str = ""
    cost_total: float | None = None
    cost_with: int = 0
    cost_missing: int = 0
    cost_text: str = NO_COST_DATA
    tip: str = ""


@dataclass(frozen=True)
class OverviewResult:
    """The panel: one row per instance in attention-rank order, plus totals.

    Totals cover only readable instances; unreadable ones are counted in
    ``unreadable`` and left out. ``contract_summaries`` holds every readable
    instance's full (uncut) contract attempts, which feeds the fleet
    activity strip.
    """

    spec: RangeSpec = field(default_factory=RangeSpec)
    rows: tuple[InstanceOverview, ...] = ()
    #: Full (uncut) contract attempt summaries behind the contract rows.
    contract_summaries: tuple[ContractAttempt, ...] = ()
    #: Outcome-label display names by slug, merged over the contract rows.
    contract_labels: dict[str, str] = field(default_factory=dict)
    readable: int = 0
    unreadable: int = 0
    total_cost: float = 0.0
    total_with: int = 0
    total_missing: int = 0
    total_attempts: int = 0


def _outcome_text(counts: dict[str, int], labels: dict[str, str]) -> str:
    """Counts in label order, e.g. ``Delivered: 2`` (display only)."""
    return contract_outcome_text(counts, labels)


def summarize_contract_instance(
    *,
    name: str,
    state: str,
    container_id: str,
    reach: str,
    rank: int,
    window: str,
    summaries: tuple[ContractAttempt, ...] | list[ContractAttempt],
    total: int,
    unreadable: int,
) -> InstanceOverview:
    """Aggregate one parsed contract attempt list into a panel row.

    ``summaries`` is already range-filtered; ``total`` stays the full
    listing's so the card reads "X of Y attempts". Outcomes group by
    ``outcome.label`` (display only); every attempt counts as missing cost
    data, never zero.
    """
    rows = tuple(summaries)
    counts, labels = counts_by_label(rows)
    if not rows:
        if total == 0:
            cost_text = NO_ATTEMPTS_YET
        else:
            cost_text = NO_ATTEMPTS_IN_WINDOW
    else:
        cost_text = NO_COST_DATA
    outcome_text = _outcome_text(counts, labels)
    if rows:
        tip = f"{name} · {len(rows)} of {total} attempts"
        if outcome_text:
            tip += f" · {outcome_text}"
        tip += f" · Cost {cost_text}"
    else:
        tip = f"{name} · {cost_text}"
    return InstanceOverview(
        name=name,
        state=state,
        container_id=container_id,
        reach=reach,
        rank=rank,
        ok=True,
        window=window,
        total=total,
        shown=len(rows),
        unreadable=unreadable,
        counts=counts,
        outcome_text=outcome_text,
        cost_total=None,
        cost_with=0,
        cost_missing=len(rows),
        cost_text=cost_text,
        tip=tip,
    )


def error_instance(
    *,
    name: str,
    state: str,
    container_id: str,
    reach: str,
    rank: int,
    window: str,
    error: str,
) -> InstanceOverview:
    """A panel row for an instance whose attempt list could not be read."""
    return InstanceOverview(
        name=name,
        state=state,
        container_id=container_id,
        reach=reach,
        rank=rank,
        ok=False,
        error=error,
        window=window,
        tip=f"{name} · {reach} · {error}",
    )


def overview_legend(result: OverviewResult) -> list[LegendEntry]:
    """Legend entries for the outcome labels present, sorted by label."""
    contract_counts: dict[str, int] = {}
    for row in result.rows:
        if row.ok:
            for key, count in row.counts.items():
                contract_counts[key] = contract_counts.get(key, 0) + count
    if not contract_counts:
        return []
    labels = dict(result.contract_labels)
    ordered = sorted(contract_counts, key=lambda k: labels.get(k, k))
    shapes = (
        OUTCOME_SHAPES["complete"],
        OUTCOME_SHAPES["incomplete"],
        OUTCOME_SHAPES["handoff"],
        OUTCOME_SHAPES["infrastructure_error"],
        OUTCOME_SHAPES["no_changes"],
        OUTCOME_SHAPES["other"],
    )
    return [
        LegendEntry(
            key=key,
            label=labels.get(key, key),
            shape=shapes[index % len(shapes)],
        )
        for index, key in enumerate(ordered)
    ]


def overview_chart_keys(result: OverviewResult) -> list[str]:
    """Bar keys for the overview charts: outcome-label slugs."""
    slugs = sorted(
        result.contract_labels, key=lambda k: result.contract_labels[k]
    )
    return slugs


def overview_chart_labels(result: OverviewResult) -> dict[str, str]:
    """Display labels for :func:`overview_chart_keys` (slugs stay display)."""
    return dict(result.contract_labels)


def overview_strip(
    result: OverviewResult, spec: RangeSpec, now: float
) -> list[ContractStripDay]:
    """Fleet-wide 90-day activity strip, oldest day first.

    Contract summaries group by outcome-label slug; buckets carry that key
    space, so the template renders every attempt under
    :func:`overview_chart_keys`.
    """
    if not result.contract_summaries:
        return []
    return list(contract_day_strip(result.contract_summaries, spec, now))


#: Stopped contract instances run no exec: they read as error rows, like
#: instances whose attempt list cannot be read.
CONTRACT_STOPPED_MESSAGE = (
    "Attempt list is unavailable for this instance: it is not running."
)

#: Contract rows without an exec user cannot run an exec either, but the
#: misconfiguration reads differently from a stopped instance.
CONTRACT_NO_EXEC_USER_MESSAGE = (
    "Attempt list is unavailable for this instance: its exec user is missing."
)

#: Rows without a readable contract snapshot (role-label-only containers,
#: misconfigured or duplicated addresses) are never polled, exec'd, copied
#: or read: they read as error rows with their headline as the reason.
UNSUPPORTED_ROW_MESSAGE = (
    "Attempt list is unavailable for this instance: "
    "it is not a readable contract instance."
)


async def _read_stopped_contract_history(
    row: FleetRow,
    gateway,
    *,
    now: float,
    contract_cap: int,
    spec: RangeSpec | None,
) -> ContractHistoryResult | str:
    """Page offline ``attempts list`` for a stopped contract instance.

    The instance is re-inspected and its image runs through the Offline Read
    helper under the instance's lock, so Attempt history renders what it
    would have rendered while running. A running re-inspect or a helper
    ``instance_running`` refusal reads as the started message; an invalid
    image, volume or destination reads as unavailable; a gone volume reads
    as the gone message; a helper timeout reads as a could-not-read message.
    Never raises.
    """
    try:
        info = await gateway.inspect_offline(row.container_id)
    except FileNotFoundError:
        return LOGS_GONE_MESSAGE
    except GatewayError as exc:
        lowered = str(exc).lower()
        if "no such" in lowered or "not found" in lowered:
            return LOGS_GONE_MESSAGE
        return f"Could not read the Attempt list: {exc}"
    except Exception as exc:  # one bad instance never fails the caller
        return f"Could not read the Attempt list: {exc}"
    if info.running:
        return OFFLINE_STARTED_MESSAGE
    get_lock = getattr(gateway, "offline_lock", None)
    lock = get_lock(row.container_id) if callable(get_lock) else None
    try:
        if lock is not None:
            async with lock:
                result = await collect_contract_history_offline(
                    gateway,
                    info.image,
                    info.mounts,
                    row.exec_user,
                    spec if spec is not None else RangeSpec(preset="all"),
                    now=now,
                    cap=contract_cap,
                    instance_name=row.name,
                )
        else:
            result = await collect_contract_history_offline(
                gateway,
                info.image,
                info.mounts,
                row.exec_user,
                spec if spec is not None else RangeSpec(preset="all"),
                now=now,
                cap=contract_cap,
                instance_name=row.name,
            )
    except FileNotFoundError:
        return LOGS_GONE_MESSAGE
    except ControlTimeoutError as exc:
        return f"Could not read the Attempt list: {exc}"
    except Exception as exc:  # one bad instance never fails the caller
        return f"Could not read the Attempt list: {exc}"
    if not result.ok:
        return result.error or "Attempt list not recognised"
    return result


async def read_full_history(
    row: FleetRow,
    gateway,
    *,
    now: float,
    contract_cap: int = HISTORY_CAP_DEFAULT,
    spec: RangeSpec | None = None,
) -> ContractHistoryResult | str:
    """Every attempt summary of one instance, or why not.

    Contract-path rows page the online ``attempts list`` newest-first
    through the shared contract history reader: paging stops at the first
    attempt starting before ``spec`` (``all`` pages to ``contract_cap``);
    stopped contract instances read the same reader offline through the
    helper. Each read is bounded only by the gateway's own timeouts: a slow
    read can never cancel the gateway mid-exec and orphan a ``docker``
    child. Any failure comes back as a display message, never an exception.
    Rows without a readable contract snapshot are never read. Every attempt
    ID from a listing is remembered per instance as an addressable ID for
    the Attempt page.
    """
    if getattr(row, "contract", None) is None:
        return UNSUPPORTED_ROW_MESSAGE
    if not getattr(row, "exec_user", None):
        return CONTRACT_NO_EXEC_USER_MESSAGE
    if row.state != "running":
        return await _read_stopped_contract_history(
            row, gateway, now=now, contract_cap=contract_cap, spec=spec
        )
    try:
        result = await collect_contract_history(
            gateway,
            row.container_id,
            row.exec_user,
            spec if spec is not None else RangeSpec(preset="all"),
            now=now,
            cap=contract_cap,
            instance_name=row.name,
        )
    except FileNotFoundError:
        return LOGS_GONE_MESSAGE
    except Exception as exc:  # one bad instance never fails the caller
        return f"Could not read the Attempt list: {exc}"
    if not result.ok:
        return result.error or "Attempt list not recognised"
    return result


async def _read_one(
    row: FleetRow,
    gateway,
    semaphore: asyncio.Semaphore,
    *,
    spec: RangeSpec,
    now: float,
    contract_cap: int = HISTORY_CAP_DEFAULT,
) -> tuple[InstanceOverview, ContractHistoryResult | None]:
    """Read and aggregate one instance; any failure becomes an error row."""
    base = {
        "name": row.name,
        "state": row.state,
        "container_id": row.container_id,
        "reach": row.reach,
        "rank": row.rank,
        "window": "all",
    }
    async with semaphore:
        full = await read_full_history(
            row, gateway, now=now, contract_cap=contract_cap, spec=spec
        )
    if isinstance(full, str):
        return error_instance(error=full, **base), None
    cut = apply_contract_range(tuple(full.summaries), spec, now)
    inst = summarize_contract_instance(
        summaries=cut,
        total=full.total,
        unreadable=full.unreadable,
        **base,
    )
    return inst, full


async def collect_overview(
    rows: list[FleetRow],
    gateway,
    *,
    spec: RangeSpec | None = None,
    now: float | None = None,
    max_concurrent_execs: int = 4,
    contract_cap: int = HISTORY_CAP_DEFAULT,
) -> OverviewResult:
    """Aggregate the panel rows for fleet rows (already in attention-rank order).

    Every instance is read in parallel (bounded by ``max_concurrent_execs``
    in flight), each read bounded only by the gateway's own timeouts, so one
    slow or failing instance neither delays nor breaks the panel, then cut
    to ``spec`` (the default range when omitted). Contract rows page the
    online ``attempts list`` up to ``contract_cap`` and group outcomes by
    ``outcome.label``; their attempts count as missing cost data, never
    zero. Row order follows the input order.
    """
    if max_concurrent_execs < 1:
        raise ValueError(f"max concurrent execs must be >= 1: {max_concurrent_execs}")
    at = time.time() if now is None else now
    spec = RangeSpec() if spec is None else spec
    semaphore = asyncio.Semaphore(max_concurrent_execs)
    reads = (
        _read_one(row, gateway, semaphore, spec=spec, now=at, contract_cap=contract_cap)
        for row in rows
    )
    results = await asyncio.gather(*reads)
    parts = [inst for inst, _ in results]
    total_cost = sum(row.cost_total for row in parts if row.cost_total is not None)
    contract_labels: dict[str, str] = {}
    for _, full in results:
        if isinstance(full, ContractHistoryResult):
            _, labels = counts_by_label(full.summaries)
            for key, label in labels.items():
                contract_labels.setdefault(key, label)
    return OverviewResult(
        spec=spec,
        rows=tuple(parts),
        contract_summaries=tuple(
            s for _, full in results if full for s in full.summaries
        ),
        contract_labels=contract_labels,
        readable=sum(1 for row in parts if row.ok),
        unreadable=sum(1 for row in parts if not row.ok),
        total_cost=total_cost,
        total_with=sum(row.cost_with for row in parts if row.ok),
        total_missing=sum(row.cost_missing for row in parts if row.ok),
        total_attempts=sum(row.shown for row in parts if row.ok),
    )
