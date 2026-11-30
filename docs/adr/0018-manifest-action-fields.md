# Read Attempt actions from the archive manifest's action fields

Since contract 1.2 an archive manifest entry may carry the action link
fields (`at`, `call_id`, `tool`, `origin`, `conversation`). They let the
dashboard group `tool_call` / `tool_result` / `model_output` members into
actions without parsing any backend's event text or transcript shape.

## Decision

- **One action model from the manifest.** One `tool_call` plus one
  `tool_result` sharing one equal, nonempty `call_id` is one paired action;
  every `model_output` entry is its own action. Pairing is exact: a missing,
  unmatched or ambiguous (duplicated) ID stays separate and never silently
  pairs, and no heuristic ever fills a gap in an ID-based action. A
  `model_output` entry is never treated as part of a call: the released
  contract defines no such grouping.
- **Validation through the pinned library.** Manifest entries validate
  through the pinned `agent-operator-contract` validators, which tolerate
  unknown fields and reject unknown kinds. Where failure is confined to
  malformed optional action metadata, only those fields are quarantined
  (with a warning) and the sanitized document re-validates; a failure in a
  path, kind, size or hash still rejects the whole manifest.
- **The timeline merges Contract Events with actions.** Dated rows order
  chronologically (valid timestamps normalized to UTC), events before actions
  at a tie, then event line number / manifest index within each source. Rows
  with missing or invalid timestamps sort after dated rows in source order
  without implying chronology. An action takes its call timestamp, or its
  result timestamp when there is no call. The merged rows page at 200, like
  the legacy Attempt page. Contract Events are preserved even when an
  artifact appears to describe the same activity.
- **Previews stay verified per slot.** Each artifact slot independently uses
  the authorized verified route (size and `sha256` check, 256 KiB preview cap
  naming the true size, full verified download). An unsealed mismatch retries
  once, then shows the still-changing message; a sealed mismatch is a
  verification error without retry. One slot failure renders inline in that
  slot and leaves the sibling intact. The unsealed `still changing` header
  notice stays.
- **The manifest panel lists only unreferenced files.** Below the timeline a
  closed `<details>` section lists the complement of artifact paths no action
  refers to (so unknown kinds and unrepresented artifacts stay discoverable),
  with sizes; the complete manifest downloads from the authorized Attempt
  show data, never from the per-member export stream.
- **Activity reads the same model.** Now / Last call on a 1.2 archive derive
  from the same manifest actions with the same exact pairing (this amends
  ADR 0017's Activity data-source decision): a fresh complete Attempt show
  manifest for the refresh, then one multi-member export for the selected
  previews (two execs; a path-filtered export is never assumed complete).
  The latest dated action (source-order tie-break) decides Now: an
  unambiguous unmatched call reads as awaiting result, a paired call or a
  model output means no active call was observed, and an unmatched result or
  an ambiguous ID is never a running call. Last call is the latest dated
  complete uniquely paired call by call time, with a time-unknown note when
  no dated pair exists. No actions means no activity observed.
- **Fallback keeps today's parsers.** For 1.0/1.1 archives without link
  fields the timeline and the widget keep the native-event-text then
  transcript parsers with FIFO `paired by order` pairs. Transcript-derived
  fallback slots verify the source transcript against its manifest first,
  then extract a bounded fragment through a distinct fragment path, and never
  claim an independent `sha256`.

## Considered Options

- **Keep parsing event text and transcripts on every version.** That would
  keep the backend-specific shapes (`contract_activity.py` today branches on
  simple-coding-agent's native events versus coding-agent's transcript)
  forever, and any new producer would need a new parser. Rejected: the
  contract now describes actions the same way on both backends.
- **Pair 1.2 entries by order when IDs are missing.** That would hide
  producer bugs (a dropped result would silently attach to the next call)
  behind confident UI. Rejected: gaps render as gaps.

## Consequences

- Sealed-cache and no-unsealed-caching rules are unchanged (ADR 0014,
  ADR 0016): verification still happens on every read, and the manifest
  download rebuilds from the authorized show.
- The 1.0/1.1 fallback parsers stay until both producers ship 1.2, then they
  can be removed with their `paired by order` labels.

Amends ADR 0017 (the Activity widget's data source).
