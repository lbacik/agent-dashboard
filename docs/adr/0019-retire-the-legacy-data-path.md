# Retire the legacy data path

The contract label (`io.github.lbacik.agent-operator.contract`) is the only
route in to polling, reads and Control. Containers carrying only the legacy
`io.github.lbacik.simple-coding-agent.role` label are still discovered, but
render as a single unsupported Fleet row and are never polled, exec'd,
copied or controlled. The telemetry v1 poll, the in-container collectors,
the Attempt log / progress readers, the `docker cp` stopped-instance reads,
the legacy Control actions and the legacy reply reader are removed, with
their argv builders and argv pins. Views keep the operator-visible layout
pinned by ADR 0017 and render it from the contract data only.

## Decision

- **Discovery:** the role label query stays (so role-only containers do not
  vanish silently), but the contract label gates everything else. A
  container carrying only the role label becomes one unsupported row:
  "no contract label: add the agent-operator discovery labels". That row
  has no polling, no exec, no copy, no Offline Read helper, and no read or
  Control action, including through direct URLs and after a label change
  with cached state. A container carrying both labels renders as one
  contract instance. A container carrying neither label is not listed. The
  duplicate-address and misconfiguration safeguards and the all-or-nothing
  discovery failure behaviour are unchanged.
- **Read path:** only the contract `status` / `attempts` / `export` members
  (plus discovery, inspect, the Offline Read helper and contract Control)
  remain. Shared helpers the contract views need (duration formatting, the
  event/file helpers the contract Activity and Attempt code reads, the
  polling-cycle pieces the contract poll still uses) are retained, not
  deleted with the legacy readers.
- **Control:** only contract mutations remain, bound by instance name with
  the request-ID / expect-repo guards. New audit entries carry the
  `contract` protocol. Old append-only records with the `legacy` protocol
  stay on disk unmigrated and keep parsing wherever old records are
  consumed. The fail-closed submit write is unchanged.
- **Views:** the dual-path branches collapse into the single contract
  rendering. The operator-visible layout (rail item with budget bar, fleet
  matrix figure cells, cockpit columns with the numbered Control-console /
  Identity-and-last-attempt / Activity / Current-attempt /
  Attempt-statistics / Recent-events modules, Current attempt rows with
  unknown/fallback rows, Activity Now / Last-call panes) is preserved;
  byte-identical HTML is not required. The parity harness is replaced by
  direct contract-view tests; its independent contract coverage (archive
  integrity / manifest verification, torn-read retry, contract argv pins)
  moves into the remaining suites.
- **Fixtures:** the legacy copies (`tests/fixtures/agentctl/`,
  `tests/fixtures/contract/v1/`) and their source pointer go away.
  Contract-path fixtures keep loading from the pinned contract package
  data at test time, never copied.

## Release note

Upgrading requires every managed container to carry all four
agent-operator discovery labels (`contract`, `instance`, `exec-user`,
`backend`). Label or retire every instance before deploying: a container
without the contract label shows only as an unsupported row with no data
and no Control.

## Consequences

- This record supersedes ADR 0003 (Attempt logs outside the contract) and
  ADR 0005 (stopped instances via `docker cp`), and the legacy part of ADR
  0006 (Control bound by container ID).
- It amends ADR 0014 (the contract label becomes the only way in; the role
  label alone yields only the unsupported row) and ADR 0017 (one view, one
  data source; the layout pin stays, the parity harness goes).
- Nothing here changes the operator-visible layout or DESIGN.md styling
  beyond collapsing the two paths into the contract rendering.
- Other repositories' parts of adoption step 5 (the legacy `agentctl`
  grammar, the legacy instance-factory scripts) are out of scope, as are
  audit-record migration and labelling the remaining unlabelled
  production instances.

Decided in [Retire the legacy data path](https://github.com/lbacik/agent-dashboard/issues/221),
the dashboard's part of adoption step 5
(`agent-operator-contract`, "remove the telemetry v1 path and the legacy
log reading from agent-dashboard").
